package org.cgutman.usbip.server;

import java.io.IOException;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.InetAddress;
import java.util.concurrent.ConcurrentHashMap;

import org.cgutman.usbip.server.protocol.ProtoDefs;
import org.cgutman.usbip.server.protocol.cli.CommonPacket;
import org.cgutman.usbip.server.protocol.cli.DevListReply;
import org.cgutman.usbip.server.protocol.cli.ImportDeviceReply;
import org.cgutman.usbip.server.protocol.cli.ImportDeviceRequest;
import org.cgutman.usbip.server.protocol.dev.UsbIpDevicePacket;
import org.cgutman.usbip.server.protocol.dev.UsbIpSubmitUrb;
import org.cgutman.usbip.server.protocol.dev.UsbIpUnlinkUrb;

public class UsbIpServer {
	public static final int PORT = 3240;
	
	private UsbRequestHandler handler;
    private TunnelAccess access;

    public int startTunnel(UsbRequestHandler handler, TunnelAccess access) throws IOException {
        this.access = access;
        InetAddress loopback = InetAddress.getByName("127.0.0.1");
        return start(handler, loopback, loopback, 0);
    }
	private Thread serverThread;
	private ServerSocket serverSock;
	private ConcurrentHashMap<Socket, Thread> connections = new ConcurrentHashMap<>();
	
	// Returns true if a device is now attached
	private boolean handleRequest(Socket s) throws IOException {
		CommonPacket inMsg = CommonPacket.read(s.getInputStream());
		CommonPacket outMsg;
		
		if (inMsg == null) {
			s.close();
			return false;
		}
		
		boolean res = false;
		System.out.printf("In code: 0x%x\n", inMsg.code);
		if (inMsg.code == ProtoDefs.OP_REQ_DEVLIST) {
			DevListReply dlReply = new DevListReply(inMsg.version);
			dlReply.devInfoList = access == null ? handler.getDevices() : java.util.Collections.emptyList();
			if (dlReply.devInfoList == null) {
				dlReply.status = ProtoDefs.ST_NA;
			}
			outMsg = dlReply;
		}
		else if (inMsg.code == ProtoDefs.OP_REQ_IMPORT) {
			ImportDeviceRequest imReq = (ImportDeviceRequest)inMsg;
			ImportDeviceReply imReply = new ImportDeviceReply(inMsg.version);
			
			String bus = access == null ? imReq.busid : access.resolve(imReq.busid);
            res = bus != null && handler.attachToDevice(s, bus);
			if (res) {
				imReply.devInfo = handler.getDeviceByBusId(bus);
                if (imReply.devInfo != null && access != null) {
                    imReply.devInfo.dev.busid = imReq.busid;
                }
				if (imReply.devInfo == null) {
					res = false;
				}
			}
			
			if (res) {
				imReply.status = ProtoDefs.ST_OK;
			}
			else {
				imReply.status = ProtoDefs.ST_NA;
			}
			outMsg = imReply;
		}
		else {
			return false;
		}
		
		System.out.printf("Out code: 0x%x\n", outMsg.code);
		s.getOutputStream().write(outMsg.serialize());
		return res;
	}
	
	private boolean handleDevRequest(Socket s) throws IOException {
		UsbIpDevicePacket inMsg = UsbIpDevicePacket.read(s.getInputStream());
		
		if (inMsg == null) return false;
		if (inMsg.command == UsbIpDevicePacket.USBIP_CMD_SUBMIT) {
			handler.submitUrbRequest(s, (UsbIpSubmitUrb) inMsg);
		}
		else if (inMsg.command == UsbIpDevicePacket.USBIP_CMD_UNLINK) {
			handler.abortUrbRequest(s, (UsbIpUnlinkUrb) inMsg);
		}
		else {
			return false;
		}
		
		return true;
	}
	
    public void killClient(Socket socket) {
        try { socket.close(); } catch (IOException ignored) {}
    }

    private volatile boolean running;

    private void serve(Socket socket) {
        try (Socket s = socket) {
            s.setTcpNoDelay(true);
            s.setKeepAlive(true);
            s.setSoTimeout(10000);
            if (handleRequest(s)) {
                s.setSoTimeout(0);
                while (running && handleDevRequest(s)) { /* read next transfer */ }
            }
        } catch (IOException | RuntimeException ignored) {
            // A peer may close its probe, disconnect, or send an invalid request.
        } finally {
            connections.remove(socket);
            handler.cleanupSocket(socket);
        }
    }

    public synchronized void start(UsbRequestHandler handler, InetAddress local,
                                   InetAddress peer) throws IOException {
        start(handler, local, peer, PORT);
    }

    public synchronized int start(UsbRequestHandler handler, InetAddress local,
                                  InetAddress peer, int port) throws IOException {
        this.handler = handler;
        ServerSocket listener = new ServerSocket(port, 8, local);
        serverSock = listener;
        running = true;
        serverThread = new Thread(() -> {
            try {
                while (running) {
                    Socket s = listener.accept();
                    synchronized (this) {
                        if (!running || !peer.equals(s.getInetAddress()) || connections.size() >= 16) {
                            killClient(s);
                            continue;
                        }
                        Thread client = new Thread(() -> serve(s), "usbip-client");
                        connections.put(s, client);
                        client.start();
                    }
                }
            } catch (IOException ignored) {
                stop();
            }
        }, "usbip-accept");
        serverThread.start();
        return listener.getLocalPort();
    }

    public boolean isRunning() { return running; }

    public synchronized void stop() {
        running = false;
        if (access != null) access.clear();
        if (serverSock != null) {
            try { serverSock.close(); } catch (IOException ignored) {}
        }
        for (Socket socket : connections.keySet()) killClient(socket);
    }
}
