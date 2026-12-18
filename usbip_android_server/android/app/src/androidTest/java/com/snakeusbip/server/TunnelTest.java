package com.snakeusbip.server;

import android.app.Instrumentation;
import android.app.Activity;
import android.os.Bundle;
import android.os.SystemClock;
import org.cgutman.usbip.server.*;
import org.cgutman.usbip.server.protocol.*;
import org.cgutman.usbip.server.protocol.dev.*;
import java.io.*;
import java.net.Socket;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

// Test APK only. The USB/IP server and tunnel run in the real Android app process.
// The endpoint is a synthetic echo device. No USB permissions or Firebase data are used.
public final class TunnelTest extends Instrumentation implements UsbRequestHandler {
    private final CountDownLatch done = new CountDownLatch(1);
    private byte[] buffer;
    private Socket owner;
    private int completed;

    private boolean dashboard;
    public void onCreate(Bundle args) {
        super.onCreate(args);
        dashboard = args != null && "true".equals(args.getString("localFirebase"));
        start();
    }

    public void onStart() {
        if (dashboard) {
            new DashboardTest().run(this);
            return;
        }
        UsbIpServer server = new UsbIpServer();
        TunnelAccess access = new TunnelAccess();
        CloudflareTunnel tunnel = null;
        Bundle result = new Bundle();
        int code = Activity.RESULT_CANCELED;
        try {
            int port = server.startTunnel(this, access);
            tunnel = new CloudflareTunnel(getTargetContext(), port);
            tunnel.start();
            long deadline = SystemClock.elapsedRealtime() + 185000;
            String previous = "";
            while (SystemClock.elapsedRealtime() < deadline) {
                String address = tunnel.getAddress();
                if (!address.isEmpty() && !address.equals(previous)) {
                    previous = address;
                    Bundle ready = new Bundle();
                    ready.putString("endpoint", address + "/" + access.grant("1-2"));
                    sendStatus(1, ready);
                }
                if (done.await(1, TimeUnit.SECONDS)) {
                    result.putInt("bytes", completed);
                    code = Activity.RESULT_OK;
                    break;
                }
            }
            if (code != Activity.RESULT_OK) result.putString("timeout", tunnel.getStatus());
        } catch (Exception e) {
            result.putString("error", e.getClass().getSimpleName());
        } finally {
            if (tunnel != null) tunnel.stop();
            server.stop();
            finish(code, result);
        }
    }

    public List<UsbDeviceInfo> getDevices() { return Collections.emptyList(); }
    public UsbDeviceInfo getDeviceByBusId(String bus) {
        UsbDeviceInfo info = new UsbDeviceInfo();
        info.dev = new UsbIpDevice();
        info.dev.path = "/mock/echo";
        info.dev.busid = bus;
        info.dev.busnum = 1;
        info.dev.devnum = 2;
        info.dev.speed = 3;
        info.interfaces = new UsbIpInterface[0];
        return info;
    }
    public synchronized boolean attachToDevice(Socket s, String bus) {
        if (owner != null || !bus.equals("1-2")) return false;
        owner = s;
        return true;
    }
    public void detachFromDevice(Socket s, String bus) { cleanupSocket(s); }
    public synchronized void cleanupSocket(Socket s) {
        if (s == owner) {
            owner = null;
            buffer = null;
            if (completed == 1048576) done.countDown();
            else completed = 0;
        }
    }
    public void abortUrbRequest(Socket s, UsbIpUnlinkUrb msg) {}
    public synchronized void submitUrbRequest(Socket s, UsbIpSubmitUrb m) {
        UsbIpSubmitUrbReply reply = new UsbIpSubmitUrbReply(m.seqNum, m.devId, m.direction, m.ep);
        if (m.direction == 0) buffer = m.outData;
        else if (buffer != null && m.transferBufferLength == buffer.length) {
            reply.inData = buffer;
            completed += buffer.length;
        } else throw new IllegalArgumentException();
        reply.actualLength = buffer.length;
        try { s.getOutputStream().write(reply.serialize()); }
        catch (IOException e) { throw new IllegalStateException(e); }
    }
}
