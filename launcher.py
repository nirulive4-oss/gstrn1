import os
import sys
import subprocess
import threading
import time
import webview
import json
import socket
import urllib.request
from tally_api import get_active_companies

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARSER = os.path.join(BASE_DIR, "tally_xml_to_db.py")
APP = os.path.join(BASE_DIR, "app.py")
CONFIG = os.path.join(BASE_DIR, "launcher_config.json")
HTML_FILE = os.path.join(BASE_DIR, "gstr1_launcher_redesign.html")

def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()

class LauncherAPI:
    def __init__(self):
        self.window = None
        self.server_proc = None
        self.ip = get_local_ip()
        
        # State for polling
        self.logs = []
        self.progress = None
        self.api_status = {"running": False, "port": 5050}
        
        # Auto-start Flask API server on launcher start
        self.start_server()
        
    def get_updates(self):
        # Return state and clear logs
        updates = {
            "logs": self.logs.copy(),
            "progress": self.progress,
            "api_status": self.api_status
        }
        self.logs.clear()
        return updates
        
    def _add_log(self, msg, tag="info"):
        self.logs.append({"msg": msg, "tag": tag})
        
    def _set_progress(self, pct, label, status):
        self.progress = {"pct": pct, "label": label, "status": status}
        
    def fetch_companies(self, tally_url):
        try:
            tally_url = str(tally_url).strip()
            if tally_url.startswith("http://"):
                tally_url = tally_url[7:]
            if ":" in tally_url:
                host, port = tally_url.split(":")
            else:
                host, port = tally_url, 9000
                
            from tally_license import verify_tally_license
            
            # Load expected serial from config
            expected_serial = "745408854"
            if os.path.exists(CONFIG):
                with open(CONFIG, 'r') as f:
                    conf = json.load(f)
                    expected_serial = conf.get("serial_number", expected_serial)
                    
            success, msg = verify_tally_license(host, port, expected_serial)
            if not success:
                self._add_log(msg, 'error')
                # If it's a mismatch, Tally is actually connected!
                is_connected = "Mismatch" in msg
                return {"connected": is_connected, "companies": []}
                
            comps = get_active_companies(host, int(port))
            return {"connected": True, "companies": comps}
        except Exception as e:
            self._add_log(f'Error fetching companies: {str(e).replace(chr(39), chr(34))}', 'error')
            return {"connected": False, "companies": []}

    def fetch_data(self, params):
        import json
        try:
            self._add_log(f"Received fetch_data call with params type: {type(params).__name__}", "info")
            if isinstance(params, str):
                params = json.loads(params)
                
            tally_url = str(params.get('tally_url', '')).strip()
            companies = params.get('companies', [])
            from_month = params.get('from_month')
            to_month = params.get('to_month')
            wipe = params.get('wipe', False)
            
            if tally_url and not tally_url.startswith('http://') and not tally_url.startswith('https://'):
                tally_url = 'http://' + tally_url
                
            # Perform License Check before fetching data too!
            if ":" in tally_url.replace("http://", "").replace("https://", ""):
                host, port = tally_url.replace("http://", "").replace("https://", "").split(":")
            else:
                host, port = tally_url.replace("http://", "").replace("https://", ""), 9000
                
            from tally_license import verify_tally_license
            # Default allowed serial numbers
            expected_serial = ["745408854", "732105108"]
            
            if os.path.exists(CONFIG):
                with open(CONFIG, 'r') as f:
                    conf = json.load(f)
                    # If config provides a specific serial, use it (can be string or list)
                    if "serial_number" in conf:
                        expected_serial = conf["serial_number"]
                    
            success, msg = verify_tally_license(host, port, expected_serial)
            if not success:
                self._add_log(msg, 'error')
                self._set_progress(0, 'Failed', 'License Mismatch')
                return
                
            def run():
                self._add_log('--- Multi-Company Tally API Sync ---', 'info')
                
                try:
                    for idx, comp in enumerate(companies):
                        comp_idx_str = f"[{idx+1}/{len(companies)}]"
                        self._add_log(f'>>> Syncing {idx+1}/{len(companies)}: {comp}', 'info')
                        pct = int(((idx) / len(companies)) * 80)
                        self._set_progress(pct, f'{comp_idx_str} Syncing {comp}', 'Parsing vouchers...')
                        
                        args = [sys.executable, "-u", PARSER,
                                "--tally-url", tally_url,
                                "--company", comp,
                                "--from-date", from_month,
                                "--to-date", to_month]
                                
                        if idx == 0 and wipe:
                            args.append("--recreate")
                            
                        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                              text=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                        for line in proc.stdout:
                            clean_line = line.strip().replace("'", "\\'")
                            tag = "info"
                            if "error" in clean_line.lower(): tag = "error"
                            elif "warning" in clean_line.lower(): tag = "warn"
                            elif "complete" in clean_line.lower() or "inserted" in clean_line.lower() or "successfully" in clean_line.lower(): tag = "success"
                            
                            if "PROGRESS:" in clean_line:
                                import re
                                match = re.search(r"PROGRESS:(\d+)/(\d+):(\d+)%", clean_line)
                                if match:
                                    current_v, total_v, sub_pct = match.groups()
                                    overall_pct = int(((idx + (int(sub_pct) / 100)) / len(companies)) * 80)
                                    self._set_progress(overall_pct, f'{comp_idx_str} Syncing {comp}', f'Fetched {current_v} of {total_v} vouchers...')
                            
                            self._add_log(clean_line, tag)
                        proc.wait()
                    
                    self._add_log('--- All companies synced successfully! ---', 'success')
                    self._set_progress(90, 'Sync Complete', 'Starting Server...')
                    
                    # Auto start server
                    self.start_server()
                    
                except Exception as e:
                    self._add_log(f'Error inside run: {str(e).replace(chr(39), chr(34))}', 'error')
                        
                return True
                
            threading.Thread(target=run, daemon=True).start()
            return True
        except Exception as outer_e:
            self._add_log(f'Error parsing fetch_data params: {str(outer_e)}', 'error')
            raise outer_e
        
    def start_server(self):
        if getattr(self, 'server_running', False):
            self._set_progress(100, 'Ready', 'Server already running on port 5050')
            return

        self._add_log('Starting Flask API server...', 'info')
        
        def run_flask():
            try:
                import app
                app.app.run(host="0.0.0.0", port=5050, threaded=True, debug=False, use_reloader=False)
            except Exception as e:
                self._add_log(f'Flask server error: {str(e)}', 'error')

        t = threading.Thread(target=run_flask, daemon=True)
        t.start()

        def check():
            time.sleep(2)
            self.server_running = True
            self.api_status = {"running": True, "port": 5050}
            self._add_log('Server started on port 5050', 'success')
            self._set_progress(100, 'Ready', 'Server running on port 5050')

        threading.Thread(target=check, daemon=True).start()
        
    def recalculate(self):
        if not (self.server_running):
            self._add_log('Server is not running. Fetch data first.', 'error')
            return
            
        self._add_log('Recalculating in memory...', 'warn')
            
        def run():
            try:
                req = urllib.request.Request("http://127.0.0.1:5050/api/reload", data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=900) as r:
                    info = json.loads(r.read().decode("utf-8", "replace")).get("data", {})
                v = info.get("vouchers", "?")
                self._add_log(f'Recalculated in memory ✓ — {v} vouchers', 'success')
            except Exception as e:
                self._add_log(f'Recalculate failed: {str(e).replace(chr(39), chr(34))}', 'error')
        threading.Thread(target=run, daemon=True).start()
        
    def open_dashboard(self):
        if not getattr(self, 'server_running', False):
            self.start_server()
            time.sleep(1)
        import webbrowser
        webbrowser.open("http://127.0.0.1:5050")
        
ICON_PATH = os.path.join(BASE_DIR, "logo.ico")

def set_window_icon():
    if not (os.name == 'nt' and os.path.exists(ICON_PATH)):
        return
    for _ in range(10):
        time.sleep(0.4)
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, "GSTR-1 Launcher - Trofeo Solution")
            if hwnd:
                hicon = user32.LoadImageW(0, ICON_PATH, 1, 0, 0, 0x0010)
                if hicon:
                    user32.SendMessageW(hwnd, 0x0080, 0, hicon) # WM_SETICON, ICON_SMALL
                    user32.SendMessageW(hwnd, 0x0080, 1, hicon) # WM_SETICON, ICON_BIG
                    break
        except Exception:
            pass

def main():
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('trofeo.gstr1.launcher.v1')
        except Exception:
            pass
            
    api = LauncherAPI()
    window = webview.create_window('GSTR-1 Launcher - Trofeo Solution', HTML_FILE, js_api=api, width=860, height=640)
    api.window = window
    
    if os.name == 'nt':
        threading.Thread(target=set_window_icon, daemon=True).start()
        
    try:
        webview.start(icon=ICON_PATH if os.path.exists(ICON_PATH) else None)
    except Exception:
        webview.start()

if __name__ == '__main__':
    main()
