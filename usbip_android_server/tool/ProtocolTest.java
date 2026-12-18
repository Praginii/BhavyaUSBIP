import java.io.*;
import java.net.*;
import java.nio.ByteBuffer;
import java.util.List;
import org.cgutman.usbip.server.*;
import org.cgutman.usbip.server.protocol.*;
import org.cgutman.usbip.server.protocol.dev.*;

/** Standalone host test. No Android SDK, USB hardware or Firebase account needed. */
public class ProtocolTest implements UsbRequestHandler {
    private final UsbDeviceInfo info = new UsbDeviceInfo();
    private static int port;
    private static final InetAddress LOCAL = InetAddress.getLoopbackAddress();

    ProtocolTest() {
        info.dev = new UsbIpDevice();
        info.dev.path = "/dev/bus/usb/001/002";
        info.dev.busid = "1-2";
        info.dev.busnum = 1;
        info.dev.devnum = 2;
        info.dev.idVendor = 0x1234;
        info.dev.idProduct = 0x5678;
        info.interfaces = new UsbIpInterface[0];
    }

    public List<UsbDeviceInfo> getDevices() { return List.of(info); }
    public UsbDeviceInfo getDeviceByBusId(String bus) { return info; }
    public boolean attachToDevice(Socket s, String bus) { return info.dev.busid.equals(bus); }
    public void detachFromDevice(Socket s, String bus) {}
    public void cleanupSocket(Socket s) {}
    public void abortUrbRequest(Socket s, UsbIpUnlinkUrb m) {}
    public void submitUrbRequest(Socket s, UsbIpSubmitUrb m) {
        var reply = new UsbIpSubmitUrbReply(m.seqNum, m.devId, m.direction, m.ep);
        reply.inData = new byte[]{1, 2, 3};
        reply.actualLength = 3;
        try { s.getOutputStream().write(reply.serialize()); }
        catch (IOException e) { throw new AssertionError(e); }
    }

    static Socket request(String bus) throws IOException {
        Socket socket = new Socket(LOCAL, port);
        socket.setSoTimeout(2500);
        ByteBuffer packet = ByteBuffer.allocate(bus == null ? 8 : 40);
        packet.putShort((short)0x111).putShort((short)(bus == null ? 0x8005 : 0x8003)).putInt(0);
        if (bus != null) packet.put(bus.getBytes());
        socket.getOutputStream().write(packet.array());
        return socket;
    }

    static void require(boolean ok) {
        if (!ok) throw new AssertionError("Unexpected USB/IP response");
    }

    public static void main(String[] args) throws Exception {
        if (args.length == 1 && args[0].equals("--mock-origin")) {
            TunnelAccess access = new TunnelAccess();
            UsbIpServer mock = new UsbIpServer();
            try {
                int mockPort = mock.startTunnel(new ProtocolTest(), access);
                System.out.println(mockPort + " " + access.grant("1-2"));
                System.in.read();
            } finally {
                mock.stop();
            }
            return;
        }
        UsbIpServer server = new UsbIpServer();
        port = server.start(new ProtocolTest(), LOCAL, LOCAL, 0);
        try {
            try (Socket s = request(null)) {
                var data = ByteBuffer.wrap(s.getInputStream().readNBytes(324));
                require(data.getInt() == 0x01110005 && data.getInt() == 0 && data.getInt() == 1);
                require(data.getInt(12 + 300) == 0x12345678);
            }
            try (Socket s = request("1-3")) {
                require(ByteBuffer.wrap(s.getInputStream().readNBytes(8)).getInt(4) != 0);
            }
            try (Socket s = request("1-2")) {
                var input = s.getInputStream();
                var data = ByteBuffer.wrap(input.readNBytes(320));
                require(data.getInt() == 0x01110003 && data.getInt() == 0);
                var submit = ByteBuffer.allocate(48).putInt(1).putInt(7).putInt(0x10002)
                    .putInt(1).putInt(1).putInt(0).putInt(3);
                s.getOutputStream().write(submit.array());
                var reply = ByteBuffer.wrap(input.readNBytes(51));
                require(reply.getInt() == 3 && reply.getInt() == 7 && reply.getInt(24) == 3 && reply.get(50) == 3);
                submit.putInt(24, -1);
                s.getOutputStream().write(submit.array());
                require(input.read() == -1);
            }
        } finally {
            server.stop();
        }
        TunnelAccess access = new TunnelAccess();
        String alias = access.grant("1-2");
        require(alias.length() < 32 && alias.equals(access.grant("1-2")));
        UsbIpServer remote = new UsbIpServer();
        port = remote.startTunnel(new ProtocolTest(), access);
        try {
            try (Socket s = request(null)) {
                require(ByteBuffer.wrap(s.getInputStream().readNBytes(12)).getInt(8) == 0);
            }
            try (Socket s = request("1-2")) {
                require(ByteBuffer.wrap(s.getInputStream().readNBytes(8)).getInt(4) != 0);
            }
            try (Socket s = request(alias)) {
                byte[] data = s.getInputStream().readNBytes(320);
                require(ByteBuffer.wrap(data).getInt(4) == 0);
                require(new String(data, 264, alias.length()).equals(alias));
            }
            access.revoke("1-2");
            try (Socket s = request(alias)) {
                require(ByteBuffer.wrap(s.getInputStream().readNBytes(8)).getInt(4) != 0);
            }
            require(!alias.equals(access.grant("1-2")));
        } finally {
            remote.stop();
        }
        System.out.println("PASS: list, import, transfer, invalid length, private tunnel, revocation");
    }
}
