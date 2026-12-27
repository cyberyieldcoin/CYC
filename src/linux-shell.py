#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC Core Linux 原生窗口外壳（bin/cyc-qt 的实现）。

GTK3 窗口内嵌 WebKitGTK 显示节点自带的钱包界面：有原生标题栏
（左侧蓝色 CY 图标 + "CYC Core - <钱包名>"，跟随页面 document.title），
没有浏览器、没有地址栏，界面地址只在进程内部使用、从不显示。

行为：
- 节点没跑：以子进程启动同目录的 cycd.py（参数原样透传），开窗；
  关窗时先走 RPC stop 让节点保存数据、停挖矿，再确认子进程
  （含矿工子进程）全部退出，不留孤儿。
- 节点已跑（同一数据目录）：复用开窗，不起第二个节点；
  关窗同样 RPC stop 停节点（与界面 File -> Exit 语义一致）。
- 端口被别的程序占：明确报错退出，不开窗、不露内部地址。
- 缺 GTK/WebKitGTK 依赖：打印各发行版安装包名后退出；
  绝不偷偷打开浏览器冒充原生窗口。

依赖（系统包，不捆绑）：
  Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
  Fedora/RHEL:   sudo dnf install python3-gobject gtk3 webkit2gtk4.1
  Arch:          sudo pacman -S python-gobject gtk3 webkit2gtk-4.1

打包约定（build_linux_package.py 整合时）：
  本文件与 cycd.py、cyc-coin.png 一起放进 lib/cyc/；
  bin/cyc-qt 是 sh 包装器，解符号链接定位 lib/cyc、校验 python3>=3.10 后
  exec "$PY" "$lib_dir/linux-shell.py" "$@"
  （不再启动浏览器；其余四个 bin 命令不变。）
"""
import base64
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time

VERSION = '1.0.27'
HERE = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))

INSTALL_HINT = """\
error: CYC Core needs the GTK / WebKitGTK system libraries for its
native window, and they are not installed (or not visible to this
python3). Install them with your package manager:

  Debian/Ubuntu:  sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
  Fedora/RHEL:    sudo dnf install python3-gobject gtk3 webkit2gtk4.1
  Arch:           sudo pacman -S python-gobject gtk3 webkit2gtk-4.1

Then run cyc-qt again. (The headless node, bin/cycd, needs none of
this; cyc-qt will not fall back to opening a web browser.)"""

USAGE = """\
Usage: cyc-qt [cycd options]

Opens the CYC Core wallet in a native window, starting the node first
if it is not already running. Closing the window stops the node
(mining included) and saves all data. Running cyc-qt again while the
node is up only reopens the window; it never starts a second node.

  -h, --help       show this help
  -version         show version

Node options are passed through to cycd, for example:
  -datadir=<dir>   data directory (default ~/.cyc)
  -rpcport=<port>  RPC/UI port (default 28332)
  -port=<port>     P2P port (default 28333)
  -wallet=<name>   wallet name (default "default")
  -dnsseed=0       do not auto-connect to the seed node
Run "cycd --help" for the full list.

Requires the GTK/WebKitGTK system libraries:
  Debian/Ubuntu:  sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
  Fedora/RHEL:    sudo dnf install python3-gobject gtk3 webkit2gtk4.1
  Arch:           sudo pacman -S python-gobject gtk3 webkit2gtk-4.1"""


# ---------- 参数 / 配置解析（只认外壳要用的，其余透传 cycd） ----------

def parse_args(argv):
    """返回 (opts, passthrough)。opts: datadir/rpcport/conf/wallet。"""
    opts = {'datadir': None, 'rpcport': None, 'conf': None, 'wallet': None}
    passthrough = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        name, eq, value = arg.partition('=')
        key = name.lstrip('-')
        if key in opts and name.startswith('-'):
            if not eq:
                i += 1
                value = argv[i] if i < len(argv) else ''
            opts[key] = value
            passthrough.append(arg if eq else f'{name}={value}')
        elif key in ('daemon', 'open-browser', 'foreground'):
            # 外壳自己管节点生命周期：-daemon/-open-browser/-foreground
            # 在 cyc-qt 下没有意义，吞掉不透传（窗口本身就是前台）。
            pass
        else:
            passthrough.append(arg)
        i += 1
    return opts, passthrough


def read_conf(path):
    conf = {}
    try:
        with open(path, encoding='utf-8', errors='ignore') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, _, v = line.partition('=')
                conf.setdefault(k.strip(), v.strip())
    except OSError:
        pass
    return conf


def resolve(opts):
    datadir = os.path.expanduser(os.path.expandvars(
        opts['datadir'] or '~/.cyc'))
    conf_path = (os.path.expanduser(opts['conf']) if opts['conf']
                 else os.path.join(datadir, 'cyc.conf'))
    conf = read_conf(conf_path)
    try:
        rpcport = int(opts['rpcport'] or conf.get('rpcport') or 28332)
    except ValueError:
        rpcport = -1
    wallet = opts['wallet'] or conf.get('wallet') or 'default'
    return datadir, rpcport, wallet


# ---------- 节点探活 / 启停（内部地址只在这里用，永不显示） ----------

def read_ui_token(datadir):
    try:
        with open(os.path.join(datadir, '.ui-token'), encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return ''

def http_get(port, path, timeout=3, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        conn.request('GET', path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read().decode('utf-8', 'ignore')
    finally:
        conn.close()


def probe(port, datadir=None):
    """'cyc' = 本节点界面在应答；'other' = 端口被占但不是 CYC；
    'down' = 没人监听。"""
    sock = socket.socket()
    sock.settimeout(1)
    try:
        sock.connect(('127.0.0.1', port))
    except OSError:
        return 'down', None
    sock.close()
    try:
        token = read_ui_token(datadir) if datadir else ''
        status, body = http_get(port, '/api/whoami',
                                headers={'X-CYC-Token': token})
        # whoami 验明是 CYC 节点即可，不写死版本号：
        # 旧版写死 1.0.15，节点升到 1.0.21 后自家节点被误判
        # 'other'（端口被占），1.0.22 起按 ok+version 字段认。
        who = json.loads(body) if status == 200 else {}
        if not who.get('ok') or not str(who.get('version','')).startswith('1.0.'):
            return 'other', None
        _, state_body = http_get(port, '/api/state')
        return 'cyc', json.loads(state_body)
    except Exception:
        return 'other', None


def rpc_stop(port, datadir):
    """读 .cookie 走 RPC stop（= 控制台 stop）：节点保存数据、
    停挖矿后自己退出。成功发出返回 True。"""
    try:
        with open(os.path.join(datadir, '.cookie'), encoding='utf-8') as f:
            cookie = f.read().strip()
    except OSError:
        return False
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        body = json.dumps({'method': 'stop', 'params': []})
        auth = base64.b64encode(cookie.encode()).decode()
        conn.request('POST', '/rpc', body,
                     {'Content-Type': 'application/json',
                      'Authorization': 'Basic ' + auth})
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except Exception:
        return False
    finally:
        conn.close()


def find_cycd():
    for cand in (os.path.join(HERE, 'cycd.py'),
                 os.path.join(HERE, '..', 'lib', 'cyc', 'cycd.py')):
        if os.path.isfile(cand):
            return os.path.realpath(cand)
    return None


def find_icon():
    for base in (HERE, os.path.join(HERE, '..', 'lib', 'cyc'),
                 os.path.expanduser('~/workspace/cyc-coin')):
        for name in ('cyc-coin.png', 'cyc-icon.png'):
            path = os.path.join(base, name)
            if os.path.isfile(path):
                return path
    return None


def start_node(cycd, passthrough, datadir, rpcport):
    os.makedirs(datadir, exist_ok=True)
    args = [sys.executable, cycd]
    joined = ' '.join(passthrough)
    if '-datadir' not in joined:
        args.append(f'-datadir={datadir}')
    if '-rpcport' not in joined:
        args.append(f'-rpcport={rpcport}')
    args.extend(passthrough)
    log = open(os.path.join(datadir, 'cyc-qt-node.log'), 'ab')
    env = {k: os.environ[k] for k in
           ('PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'LC_ALL',
           'LD_LIBRARY_PATH')
           if k in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1',
               PYTHONIOENCODING='utf-8')
    # 独立进程组：关窗兜底时整组（含矿工子进程）一起收干净。
    proc = subprocess.Popen(args, stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL,
                            start_new_session=True, env=env)
    log.close()
    return proc


def wait_node_up(port, proc, datadir, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        state, _ = probe(port, datadir)
        if state == 'cyc':
            return True
        if state == 'other':
            return False
        time.sleep(0.25)
    return False


def scrub(text):
    """报错文案里不许露出内部地址。"""
    return (text.replace('http://127.0.0.1', 'the local interface')
                .replace('127.0.0.1', 'localhost'))


def fail(message):
    print(scrub(message), file=sys.stderr)
    return 1


# ---------- GTK / WebKitGTK 外壳 ----------

def load_gtk():
    """导入 gi/Gtk/WebKit2；缺依赖返回 None（调用方打印安装提示）。"""
    try:
        import gi
        gi.require_version('Gtk', '3.0')
        gi.require_version('Gdk', '3.0')
        try:
            gi.require_version('WebKit2', '4.1')
        except ValueError:
            gi.require_version('WebKit2', '4.0')  # 老发行版
        from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2
        return Gdk, Gio, GLib, Gtk, WebKit2
    except (ImportError, ValueError):
        return None


class Shell:
    def __init__(self, gtk, datadir, rpcport, wallet, proc):
        self.Gdk, self.Gio, self.GLib, self.Gtk, self.WebKit2 = gtk
        self.datadir, self.rpcport, self.proc = datadir, rpcport, proc
        self.origin = f'http://127.0.0.1:{rpcport}'
        self.closing = False
        Gtk, WebKit2 = self.Gtk, self.WebKit2

        self.GLib.set_prgname('cyc-qt')
        self.GLib.set_application_name('CYC Core')

        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.window.set_title(f'CYC Core - {wallet}')
        self.window.set_default_size(1100, 760)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        try:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                self.window.set_wmclass('cyc-qt', 'CYC Core')
        except Exception:
            pass
        icon = find_icon()
        if icon:
            try:
                self.window.set_icon_from_file(icon)
                Gtk.Window.set_default_icon_from_file(icon)
            except Exception:
                pass

        # 无痕上下文：不落缓存/cookie 到磁盘；内部地址永不走代理。
        context = WebKit2.WebContext.new_ephemeral()
        try:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                manager = context.get_website_data_manager()
                manager.set_network_proxy_settings(
                    WebKit2.NetworkProxyMode.NO_PROXY, None)
        except Exception:
            pass
        context.connect('download-started', self.on_download_started)
        self.context = context

        self.view = WebKit2.WebView.new_with_context(context)
        settings = self.view.get_settings()
        settings.set_enable_javascript(True)
        settings.set_enable_developer_extras(False)
        settings.set_javascript_can_open_windows_automatically(False)
        try:
            settings.set_allow_file_access_from_file_urls(False)
            settings.set_enable_write_console_messages_to_stdout(False)
        except Exception:
            pass
        self.view.connect('notify::title', self.on_title)
        self.view.connect('script-dialog', self.on_script_dialog)
        self.view.connect('decide-policy', self.on_decide_policy)
        self.view.connect('context-menu', lambda *a: True)  # 无浏览器右键菜单
        self.view.connect('load-failed', self.on_load_failed)
        self.window.add(self.view)
        self.window.connect('delete-event', self.on_delete)
        self.window.connect('destroy', self.on_destroy)

        # 节点自己退出（界面 Exit / 控制台 stop / 崩溃）时窗口跟着关。
        self.GLib.timeout_add(1000, self.poll_node)
        # SIGINT/SIGTERM 必须走 Python signal 处理器转 idle 关窗停节点：
        # 实测 GLib.unix_signal_add 在 PyGObject 下不生效，SIGTERM
        # 直接杀外壳、节点成孤儿（1.0.22 真跑发现）。
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._on_os_signal)

    # ----- 窗口标题跟随 document.title（CYC Core - <钱包名>）-----
    def on_title(self, view, _pspec):
        title = (view.get_title() or '').strip()
        if title:
            self.window.set_title(title)

    # ----- JS alert/confirm/prompt -> 原生对话框 -----
    def on_script_dialog(self, _view, dialog):
        Gtk, WebKit2 = self.Gtk, self.WebKit2
        dtype = dialog.get_dialog_type()
        if os.environ.get('CYC_QT_DEBUG'):
            print(f'[cyc-qt] script-dialog {dtype}', file=sys.stderr,
                  flush=True)
        message = dialog.get_message() or ''
        if dtype == WebKit2.ScriptDialogType.PROMPT:
            dlg = Gtk.Dialog(title='CYC Core', transient_for=self.window,
                             modal=True)
            dlg.add_buttons('Cancel', Gtk.ResponseType.CANCEL,
                            'OK', Gtk.ResponseType.OK)
            dlg.set_default_response(Gtk.ResponseType.OK)
            box = dlg.get_content_area()
            box.set_spacing(8)
            box.set_border_width(12)
            label = Gtk.Label(label=message, xalign=0)
            label.set_line_wrap(True)
            entry = Gtk.Entry()
            entry.set_text(dialog.prompt_get_default_text() or '')
            entry.set_activates_default(True)
            entry.set_width_chars(48)
            box.add(label)
            box.add(entry)
            dlg.show_all()
            response = dlg.run()
            if response == Gtk.ResponseType.OK:
                dialog.prompt_set_text(entry.get_text())
            else:
                dialog.prompt_set_text(None)
            dlg.destroy()
            return True
        if dtype in (WebKit2.ScriptDialogType.CONFIRM,
                     WebKit2.ScriptDialogType.BEFORE_UNLOAD_CONFIRM):
            dlg = Gtk.MessageDialog(
                transient_for=self.window, modal=True,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.OK_CANCEL, text=message)
            dlg.set_title('CYC Core')
            response = dlg.run()
            dialog.confirm_set_confirmed(response == Gtk.ResponseType.OK)
            dlg.destroy()
            return True
        dlg = Gtk.MessageDialog(
            transient_for=self.window, modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK, text=message)
        dlg.set_title('CYC Core')
        dlg.run()
        dlg.destroy()
        return True

    # ----- 导航策略：只许本节点界面，其余一律拦（无地址栏可逃逸）-----
    def on_decide_policy(self, _view, decision, decision_type):
        WebKit2 = self.WebKit2
        if decision_type == WebKit2.PolicyDecisionType.RESPONSE:
            response = decision.get_response()
            mime = response.get_mime_type() or ''
            disposition = ''
            try:
                headers = response.get_http_headers()
                if headers is not None:
                    disposition = headers.get_one(
                        'Content-Disposition') or ''
            except Exception:
                pass
            can_show = getattr(_view, 'can_show_mime_type', None) or \
                getattr(_view, 'is_mime_type_supported', None)
            if 'attachment' in disposition.lower() or \
                    (mime and can_show is not None and not can_show(mime)):
                decision.download()   # /api/backup 等附件走下载信号
            else:
                decision.use()
            return True
        # NAVIGATION_ACTION / NEW_WINDOW_ACTION
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri() or ''
        if uri.startswith(self.origin + '/') or uri == self.origin:
            decision.use()
        else:
            decision.ignore()
        return True

    # ----- 下载（备份 wallet.dat）-> 原生保存对话框 -----
    def on_download_started(self, _context, download):
        if os.environ.get('CYC_QT_DEBUG'):
            print('[cyc-qt] download-started', file=sys.stderr, flush=True)
        download.connect('decide-destination', self.on_decide_destination)
        download.connect('failed', self.on_download_failed)

    def on_decide_destination(self, download, suggested_filename):
        Gtk = self.Gtk
        name = os.path.basename(suggested_filename or 'wallet.dat') \
            or 'wallet.dat'
        # 自动化/无头场景可预设目录跳过对话框（默认仍弹原生对话框）。
        preset = os.environ.get('CYC_QT_DOWNLOAD_DIR')
        if preset:
            os.makedirs(preset, exist_ok=True)
            dest = os.path.join(preset, name)
            download.set_destination(self.Gio.File.new_for_path(dest).get_uri())
            return True
        dlg = Gtk.FileChooserDialog(
            title='Backup Wallet', transient_for=self.window,
            action=Gtk.FileChooserAction.SAVE)
        dlg.add_buttons('Cancel', Gtk.ResponseType.CANCEL,
                        'Save', Gtk.ResponseType.OK)
        dlg.set_do_overwrite_confirmation(True)
        dlg.set_current_name(name)
        dlg.set_current_folder(os.path.expanduser('~'))
        response = dlg.run()
        filename = dlg.get_filename()
        dlg.destroy()
        if response == Gtk.ResponseType.OK and filename:
            download.set_destination(
                self.Gio.File.new_for_path(filename).get_uri())
        else:
            download.cancel()
        return True

    def on_download_failed(self, _download, error):
        Gtk = self.Gtk
        dlg = Gtk.MessageDialog(
            transient_for=self.window, modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text='Download failed: ' + scrub(str(error)))
        dlg.set_title('CYC Core')
        dlg.run()
        dlg.destroy()

    def on_load_failed(self, _view, _event, uri, error):
        if self.closing:
            return True
        html = ('<body style="font-family:sans-serif;padding:40px">'
                '<h2>CYC Core</h2><p>The wallet interface could not be '
                'loaded. The node may have stopped; close this window '
                'and start cyc-qt again.</p></body>')
        self.view.load_html(html, None)
        return True

    # ----- 关窗 = 停节点（含挖矿），干净退出不留孤儿 -----
    def poll_node(self):
        if self.closing:
            return False
        # WebKit 初始化会覆盖 SIGTERM 处理器，周期重申注册，
        # 保证终端 Ctrl-C / kill 能走关窗停节点而不是留孤儿。
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._on_os_signal)
        if self.proc is not None:
            if self.proc.poll() is not None:
                self.closing = True
                self.window.destroy()
                return False
        else:
            state, _ = probe(self.rpcport, self.datadir)
            if state == 'down':
                self.closing = True
                self.window.destroy()
                return False
        return True

    def _on_os_signal(self, _signum, _frame):
        self.GLib.idle_add(self._shutdown_idle)

    def _shutdown_idle(self):
        self.shutdown()
        return False

    def on_delete(self, _window, _event):
        self.shutdown()
        return True   # shutdown 里自己 destroy

    def on_destroy(self, _window):
        # 窗口被 WM 强关等没走 delete-event 的路径：同样停节点，
        # 绝不留孤儿节点/矿工。
        if not self.closing:
            self.closing = True
            self._stop_node()
        self.Gtk.main_quit()

    def shutdown(self):
        if self.closing:
            return
        self.closing = True
        self.window.hide()
        self.pump()
        self._stop_node()
        self.window.destroy()

    def _stop_node(self):
        # 1) RPC stop：节点保存数据、停挖矿子进程后自行退出。
        rpc_stop(self.rpcport, self.datadir)
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.proc is not None:
                if self.proc.poll() is not None:
                    break
            elif probe(self.rpcport, self.datadir)[0] == 'down':
                break
            self.pump()
            time.sleep(0.1)
        # 2) 兜底：自启节点的整个进程组收干净（矿工也在组内）。
        if self.proc is not None and self.proc.poll() is None:
            for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 3)):
                try:
                    os.killpg(self.proc.pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                deadline = time.time() + wait
                while time.time() < deadline and self.proc.poll() is None:
                    time.sleep(0.1)
                if self.proc.poll() is not None:
                    break
            try:
                self.proc.wait(timeout=3)
            except Exception:
                pass
        elif self.proc is None and probe(self.rpcport, self.datadir)[0] != 'down':
            print('warning: the reused node did not stop; '
                  'stop it with: bin/cyc-cli stop', file=sys.stderr)

    def pump(self):
        while self.Gtk.events_pending():
            self.Gtk.main_iteration_do(False)

    def run(self):
        self.window.show_all()
        # UI 令牌 cookie 注入：敏感 /api 与备份下载自动带上
        token = read_ui_token(self.datadir)
        if token:
            try:
                import gi
                try:
                    gi.require_version('Soup', '3.0')   # WebKit2 4.1
                except ValueError:
                    gi.require_version('Soup', '2.4')   # WebKit2 4.0
                from gi.repository import Soup
                cookie = Soup.Cookie.new('CYC_UI_TOKEN', token,
                                         '127.0.0.1', '/', 86400)
                self.context.get_cookie_manager().add_cookie(
                    cookie, None, None, None)
            except Exception as e:
                # 注入失败挖矿/发送会被拒，必须可见不能静默吞
                print(f'warning: UI token injection failed: {e}',
                      file=sys.stderr)
        self.view.load_uri(self.origin + '/')
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._on_os_signal)
        self.Gtk.main()
        return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(a in ('-h', '--help', '-help') for a in argv):
        print(USAGE)
        return 0
    if any(a in ('-version', '--version') for a in argv):
        print(f'CYC Core version {VERSION}')
        return 0

    opts, passthrough = parse_args(argv)
    datadir, rpcport, wallet = resolve(opts)
    if not (1 <= rpcport <= 65535):
        return fail(f'error: invalid RPC port: {opts["rpcport"]}')

    # 先验依赖再动节点：缺库就明确提示，绝不开浏览器冒充。
    gtk = load_gtk()
    if gtk is None:
        print(INSTALL_HINT, file=sys.stderr)
        return 1
    if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return fail('error: no graphical display found '
                    '(DISPLAY/WAYLAND_DISPLAY unset). '
                    'cyc-qt needs a desktop session; '
                    'use bin/cycd for a headless node.')

    state, node_state = probe(rpcport, datadir)
    proc = None
    if state == 'other':
        return fail(
            f'error: port {rpcport} is in use by another program, '
            f'not CYC Core.\nStop that program, or start CYC on '
            f'another port: bin/cyc-qt -rpcport=38432')
    if state == 'cyc':
        running_dir = os.path.realpath(
            (node_state or {}).get('datadir') or '')
        if running_dir != os.path.realpath(datadir):
            return fail(
                f'error: another CYC Core instance is already running '
                f'with a different data directory (port {rpcport}).\n'
                f'Stop it first, or use another port: '
                f'bin/cyc-qt -rpcport=38432')
        running_version = str((node_state or {}).get('version') or '')
        if running_version != VERSION:
            # 旧版节点（含旧外壳崩溃留下的孤儿，如 1.0.15）不能复用：
            # 它带着旧同步 bug（卡 60 块），新外壳开窗也只是看旧节点。
            # 先优雅停掉旧节点，再起本版节点，数据目录不变不丢钱包。
            print(f'stopping old CYC node {running_version or "?"} '
                  f'to start {VERSION}...', file=sys.stderr)
            if not rpc_stop(rpcport, datadir):
                return fail(
                    f'error: an old CYC node ({running_version}) is '
                    f'running and did not accept the stop request.\n'
                    f'Stop it first (bin/cyc-cli stop), then reopen '
                    f'cyc-qt.')
            deadline = time.time() + 30
            while time.time() < deadline:
                if probe(rpcport, datadir)[0] == 'down':
                    break
                time.sleep(0.25)
            else:
                return fail(
                    f'error: old CYC node ({running_version}) did not '
                    f'stop within 30 seconds.\nStop it first '
                    f'(bin/cyc-cli stop), then reopen cyc-qt.')
            state = 'down'
        # 同版本已跑节点复用开窗，不起第二个。
    if state != 'cyc' or str((node_state or {}).get('version')
                             or '') != VERSION:
        cycd = find_cycd()
        if not cycd:
            return fail('error: cannot find cycd.py next to the '
                        'cyc-qt shell. Keep the extracted CYC-Core '
                        'folder intact (bin/ next to lib/).')
        proc = start_node(cycd, passthrough, datadir, rpcport)
        if not wait_node_up(rpcport, proc, datadir):
            exited = proc.poll() is not None
            if not exited:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
            return fail(
                'error: the CYC node did not start. '
                f'See {os.path.join(datadir, "debug.log")}')

    shell = Shell(gtk, datadir, rpcport, wallet, proc)
    return shell.run()


if __name__ == '__main__':
    sys.exit(main())
