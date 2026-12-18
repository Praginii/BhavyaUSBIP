"""Local Firebase only. Requires the isolated Android instrumentation and Windows USB/IP."""
import functools, http.server, logging, os, queue, re, subprocess as sp
import sys, threading, time
from pathlib import Path
from urllib.parse import urlparse
import requests
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / 'UsbipServerAgent'))
import main as agent

serial = sys.argv[1]
adb = [str(Path(os.environ['LOCALAPPDATA'])/'Android/Sdk/platform-tools/adb.exe'), '-s', serial]
usbip = agent.get_usbip_path()
assert usbip and agent.ensure_cloudflared()
logging.disable(logging.CRITICAL)
agent.AUTH_URL = 'http://127.0.0.1:19099/identitytoolkit.googleapis.com/v1/accounts:signInWithPassword'
agent.FIREBASE_API_KEY = 'demo-bhavya-key'
agent.RTDB_URL = 'http://127.0.0.1:19000'
send = requests.Session.request


def local_only(self, method, url, **kwargs):
    parsed = urlparse(url)
    if parsed.hostname != '127.0.0.1' or parsed.port not in (19000, 19099):
        raise RuntimeError("Test allows local Firebase only")
    if parsed.port == 19000:
        kwargs['params'] = dict(kwargs.get('params') or {}, ns='demo-bhavya-default-rtdb')
    return send(self, method, url, **kwargs)


requests.Session.request = local_only
auth = agent.FirebaseAuth()
assert auth.login('attach@example.test', 'local-emulator-only')
db = agent.RtdbClient(auth)
db._request('DELETE','computers/android_test').raise_for_status()
print('Windows agent signed in to local Firebase', flush=True)


class Client:
    _client_poll_loop = agent.BhavyaApp._client_poll_loop
    _pick_host = agent.BhavyaApp._pick_host
    _is_online = agent.BhavyaApp._is_online
    _watch_connection = agent.BhavyaApp._watch_connection
    _lan_port_open = staticmethod(agent.BhavyaApp._lan_port_open)
    cli_db = db
    cli_usb = agent.UsbipClient()
    _gen = 1
    cli_running = True
    cli_selected = None
    _my_client_id = srv_comp_id = 'windows_test'
    cli_poll_event = threading.Event()
    cli_attached, _conn, cli_dev_cache, _host_cache, _user_released = {}, {}, {}, {}, {}
    cli_history = []
    _probe_every, _conn_grace, _srv_free_polls = 30, 60, 4

    def after(self, *args):
        pass


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self,*args):
        pass


def windows_state(alias):
    p = sp.run([usbip, 'port'], capture_output=True, text=True,timeout=15)
    if p.returncode:
        raise RuntimeError('usbip port unavailable')
    matches = [item for item in agent.parse_usbip_port(p.stdout) if item['bus_id']==alias]
    return [item['port'] for item in matches], alias in p.stdout


def pnp():
    cmd = "Get-PnpDevice -PresentOnly -InstanceId 'USB\\VID_1209&PID_B711*' -ErrorAction SilentlyContinue | Select-Object Status,Class,FriendlyName | Format-Table -HideTableHeaders"
    return sp.run(['powershell.exe','-NoProfile','-Command',cmd],capture_output=True,text=True,timeout=35).stdout.strip()


def record():
    return db.get_doc('computers','android_test','usb_devices','1_2') or {}


def describe(dev):
    return [dev.get(k) for k in ('command','command_status','target_client_id','status','attached_client_id')]


def android(lines):
    for line in lines:
        if 'endpoint=' not in line:
            print('Android:',line.strip()[:175],flush=True)


def wait_button(page, name, timeout=45000):
    button=page.get_by_role('button', name=name, exact=True)
    try:
        button.wait_for(timeout=timeout)
        button.click(timeout=10000)
    except Exception:
        print('Dashboard control unavailable',name,flush=True)
        print('Buttons:',page.get_by_role('button').all_text_contents()[:15],flush=True)
        page.screenshot(path='build/test-dashboard-error.png')
        raise
    print('Dashboard clicked',name,flush=True)


def network(route):
    u=urlparse(route.request.url)
    if u.hostname in ('127.0.0.1','localhost','www.gstatic.com','fonts.gstatic.com') or u.scheme in ('blob','data'):
        route.continue_()
    else:
        print('Blocked',u.hostname,flush=True)
        route.abort()


def main():
    assert not pnp(), 'Synthetic test ID already present'
    handler = functools.partial(Quiet, directory=str(root/'usbip_dashboard/build/local-web'))
    web = http.server.ThreadingHTTPServer(('127.0.0.1',0), handler)
    threading.Thread(target=web.serve_forever,daemon=True).start()
    client = Client()
    harness = None
    alias = None
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={'width':1440,'height':1080},service_workers='block')
            page.route('**/*', network)
            page.on('pageerror',lambda e: print('Page error',str(e)[:250],flush=True))
            page.on('console',lambda m: print('Browser error',m.text[:160],flush=True) if m.type=='error' else None)
            harness = sp.Popen(adb+['shell','am','instrument','-w','-r','-e','localFirebase','true',
                'com.snakeusbip.server.test/com.snakeusbip.server.TunnelTest'],stdout=sp.PIPE,stderr=sp.STDOUT,text=True)
            threading.Thread(target=android,args=(harness.stdout,),daemon=True).start()
            for _ in range(112):
                if harness.poll() is not None:
                    raise RuntimeError('Android test ended before registration')
                dev = record()
                alias = dev.get('bus_id')
                if alias: break
                time.sleep(2)
            assert alias and re.fullmatch('1-[a-z0-9]{1,29}',alias)
            print('Android device registered in local RTDB',flush=True)
            threading.Thread(target=client._client_poll_loop,args=(1,),daemon=True).start()
            page.goto('http://127.0.0.1:%s/'%web.server_port,timeout=60000)
            wait_button(page,'Connect',65000)
            attached=False
            prev=None
            for i in range(40):
                dev=record()
                state=describe(dev)
                if state!=prev:
                    print('RTDB',state,flush=True)
                    prev=state
                ports,found=windows_state(alias)
                if found and dev.get('command')=='none' and dev.get('status')=='in_use':
                    print('Windows USB/IP port',ports,flush=True)
                    attached=True
                    break
                if dev.get('command_status')=='error': break
                page.wait_for_timeout(1500)
            if attached:
                page.wait_for_timeout(4500)
                device_status=pnp()
                print('PnP:', device_status or 'Not enumerated',flush=True)
                page.screenshot(path='build/dashboard-attached.png')
            else:
                print('Windows attachment not verified',flush=True)
            if not attached and dev.get('command_status') == 'error':
                raise RuntimeError('Device command failed')
            wait_button(page,'Disconnect',20000)
            for _ in range(34):
                dev=record()
                if (dev.get('command')=='none' and dev.get('status')=='available' and not dev.get('attached_client_id')
                    and not windows_state(alias)[1] and not client.cli_attached):
                    print('RTDB after disconnect',describe(dev),flush=True)
                    break
                page.wait_for_timeout(1200)
            else:raise RuntimeError('Disconnect not confirmed')
            page.wait_for_timeout(2000)
            assert not pnp()
            page.get_by_role('button',name='Connect',exact=True).wait_for(timeout=15000)
            print("Windows PnP absent, dashboard returned to Connect",flush=True)
            page.screenshot(path='build/dashboard-detached.png')
            assert attached and 'OK' in device_status and 'Bhavya USB Test' in device_status
            print('PASS: verified Windows USB/IP attach and detach',flush=True)
            browser.close()
    finally:
        client.cli_running=False
        client.cli_poll_event.set()
        if alias:
            for host,bus in list(client.cli_usb.active_tunnels):
                if bus==alias: client.cli_usb.detach(bus,host)
        if harness is not None and harness.poll() is None:
            sp.run(adb+['shell','am','force-stop','com.snakeusbip.server'],timeout=20)
        db._request('DELETE','computers/android_test')
        auth.stop()
        web.shutdown()


if __name__=='__main__':
    main()
