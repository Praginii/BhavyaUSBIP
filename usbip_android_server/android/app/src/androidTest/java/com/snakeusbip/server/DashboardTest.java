package com.snakeusbip.server;

import android.app.Activity;
import android.app.Instrumentation;
import android.os.Bundle;
import android.os.SystemClock;
import org.cgutman.usbip.server.*;
import org.cgutman.usbip.server.protocol.*;
import org.cgutman.usbip.server.protocol.dev.*;
import org.json.JSONObject;
import java.net.Socket;
import java.util.*;
import java.nio.charset.StandardCharsets;

final class DashboardTest implements UsbRequestHandler {
    private volatile Socket owner;
    private volatile boolean paused;
    private volatile int requests;
    private static final String CLIENT = "windows_test";
    private static final String PATH = "computers/android_test";
    private static final String AUTH = "http://10.0.2.2:19099/";
    private static final String NAME = "Bhavya USB Test";

    private void report(Instrumentation runner, String step) {
        Bundle b = new Bundle();
        b.putString("step", step);
        runner.sendStatus(1, b);
    }

    public void run(Instrumentation runner) {
        Firebase cloud = new Firebase(AUTH+"identitytoolkit.googleapis.com", "http://10.0.2.2:19000",
                AUTH+"securetoken.googleapis.com", "&ns=demo-bhavya-default-rtdb");
        UsbIpServer server = new UsbIpServer();
        TunnelAccess access = new TunnelAccess();
        CloudflareTunnel tunnel = null;
        int code = Activity.RESULT_CANCELED;
        Bundle result = new Bundle();
        try {
            cloud.login("attach@example.test", "local-emulator-only");
            report(runner, "Android signed in to local Auth and accessed RTDB");
            tunnel = new CloudflareTunnel(runner.getTargetContext(), server.startTunnel(this, access));
            tunnel.start();
            String alias = access.grant("1-2");
            long deadline = SystemClock.elapsedRealtime() + 300000;
            boolean seenConnect = false;
            boolean seenDisconnect = false;
            while (SystemClock.elapsedRealtime() < deadline) {
                SystemClock.sleep(1200);
                if (tunnel.getAddress().isEmpty()) continue;
                Firebase.Snapshot old = cloud.read(PATH, true);
                JSONObject record = old.getValue().optJSONObject("usb_devices");
                record = record == null ? null : record.optJSONObject("1_2");
                if (record == null || !alias.equals(record.optString("bus_id"))) record = new JSONObject();
                boolean pending = "pending".equals(record.optString("command_status"));
                DeviceCommands.INSTANCE.apply(record, CLIENT, cloud.now(), pause -> {
                    paused = pause;
                    if (pause && owner != null) server.killClient(owner);
                    return kotlin.Unit.INSTANCE;
                });
                if (pending) {
                    report(runner, record.optString("command")+" "+record.optString("command_status"));
                    if ("done".equals(record.optString("command_status"))) {
                        seenConnect |= "connect".equals(record.optString("command"));
                        seenDisconnect |= "disconnect".equals(record.optString("command"));
                    }
                }
                record.put("name", NAME).put("bus_id",alias).put("display_bus_id","1-2")
                      .put("vid_pid","1209:B711").put("allowed_client_id",CLIENT)
                      .put("allowed_client_name","Windows Test")
                      .put("attached_client_id",owner==null ? "" : CLIENT)
                      .put("status",owner!=null ? "in_use" : paused ? "available" : "shared");
                JSONObject pc = new JSONObject().put("name","Android Test").put("engine","usbip")
                        .put("online",true).put("os","Android").put("local_ip","")
                        .put("last_seen_ms",new JSONObject().put(".sv","timestamp"))
                        .put("last_seen",System.currentTimeMillis()/1000)
                        .put("tunnel_online",true).put("tunnel_address",tunnel.getAddress())
                        .put("usb_devices",new JSONObject().put("1_2",record));
                try { cloud.write(PATH, pc, old.getEtag()); }
                catch (ConcurrentModificationException ignored) { continue; }
                if (seenConnect && seenDisconnect && owner==null && "none".equals(record.optString("command"))) {
                    result.putInt("controlTransfers", requests);
                    code = requests>0 ? Activity.RESULT_OK : Activity.RESULT_CANCELED;
                    break;
                }
            }
            if (code != Activity.RESULT_OK) result.putString("status", tunnel.getStatus());
        } catch (Exception e) {
            result.putString("error", e.getClass().getSimpleName()+" "+e.getStackTrace()[0]);
        } finally {
            if (tunnel!=null) tunnel.stop();
            server.stop();
            runner.finish(code,result);
        }
    }

    public List<UsbDeviceInfo> getDevices() { return Collections.emptyList(); }
    public UsbDeviceInfo getDeviceByBusId(String bus) {
        UsbDeviceInfo info = new UsbDeviceInfo();
        UsbIpDevice dev = new UsbIpDevice();
        dev.path="/mock/bhavya";
        dev.busid=bus;
        dev.busnum=1; dev.devnum=2; dev.speed=2;
        dev.idVendor=0x1209; dev.idProduct=(short)0xb711; dev.bcdDevice=0x100;
        dev.bConfigurationValue=1; dev.bNumConfigurations=1; dev.bNumInterfaces=1;
        UsbIpInterface iface = new UsbIpInterface();
        iface.bInterfaceClass=(byte)255;
        info.dev=dev;
        info.interfaces=new UsbIpInterface[]{iface};
        return info;
    }
    public synchronized boolean attachToDevice(Socket s,String bus) {
        if (paused || owner!=null || !"1-2".equals(bus)) return false;
        owner=s;
        return true;
    }
    public void detachFromDevice(Socket s,String bus) { cleanupSocket(s); }
    public synchronized void cleanupSocket(Socket s) { if (owner==s) owner=null; }
    public void abortUrbRequest(Socket s,UsbIpUnlinkUrb m) {}

    private static byte[] string(String value) {
        byte[] data = (" "+value).getBytes(StandardCharsets.UTF_16LE);
        data[0]=(byte)data.length;
        data[1]=3;
        return data;
    }
    private byte[] descriptor(int type,int id) {
        if (type==1) return new byte[]{18,1,0,2,0,0,0,64,9,18,17,(byte)183,0,1,1,2,3,1};
        if (type==2) return new byte[]{9,2,32,0,1,1,0,(byte)128,25,
            9,4,0,0,2,-1,0,0,0,7,5,1,2,64,0,0,7,5,(byte)129,2,64,0,0};
        if (type!=3) return null;
        switch (id) {
            case 0:return new byte[]{4,3,9,4};
            case 1:return string("Bhavya");
            case 2:return string(NAME);
            case 3:return string("EMU0001");
            case 238:return string("MSFT100 ");
            default:return null;
        }
    }
    public void submitUrbRequest(Socket s,UsbIpSubmitUrb msg) {
        UsbIpSubmitUrbReply reply=new UsbIpSubmitUrbReply(msg.seqNum,msg.devId,msg.direction,msg.ep);
        int request=msg.setup[1]&255;
        byte[] data=null;
        if (msg.ep==0) {
            requests++;
            if (request==6) data=descriptor(msg.setup[3]&255,msg.setup[2]&255);
            else if (request==32 && msg.setup[4]==4) {
                // Microsoft OS 1.0 compatible ID descriptor for the inbox WinUSB driver.
                data=new byte[40];
                data[0]=40; data[5]=1; data[6]=4; data[8]=1; data[17]=1;
                System.arraycopy("WINUSB".getBytes(StandardCharsets.US_ASCII),0,data,18,6);
            } else if (request==8) data=new byte[]{1};
            else if (request==0) data=new byte[]{0,0};
            else if (request==9 || request==11 || request==1) data=new byte[0];
        }
        if (data==null) reply.status=-32;
        else if (msg.direction==1) {
            reply.inData=data;
            reply.actualLength=Math.min(data.length,msg.transferBufferLength);
        }
        try { s.getOutputStream().write(reply.serialize()); }
        catch (java.io.IOException ignored) { cleanupSocket(s); }
    }
}
