import os
import json
import re
import tempfile
import threading
import time
import yaml

from .password import is_password_hash, verify_password

_CONFIG_FILE = "tuxd-win.conf"
_GUESS_LOCK = threading.Lock()
_CONFIG_LOCK = threading.Lock()


class ConfigAgentMixin:

    def password_check(self, given):
        stored = str((self.config.get("device", {}) or {}).get("password_hash") or "")
        if not stored:
            return None
        if not given:
            return "required"
        if verify_password(given, stored):
            return None
        with _GUESS_LOCK:
            time.sleep(1.0)
        return "incorrect"

    def handle_config_request(self, payload):
        try:
            request = json.loads(payload or "{}")
            request_id = str(request.get("request_id") or "")
            action = request.get("action")
            if not request_id or action not in ("get", "set", "set_password"):
                return

            denied = self.password_check(request.get("password"))
            if denied:
                self._send_config_response(
                    request_id, False, auth=denied,
                    error="Incorrect password" if denied == "incorrect" else "Password required",
                )
                return

            if action == "set_password":
                self._set_password_hash(str(request.get("content") or ""))
                self._send_config_response(request_id, True)
                return

            if action == "get":
                with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
                    content = f.read()
                self._send_config_response(request_id, True, content=content)
                return

            content = request.get("content")
            if not isinstance(content, str) or len(content) > 1024 * 1024:
                self._send_config_response(request_id, False, error="Configuration is missing or too large")
                return
            parsed = yaml.safe_load(content)
            if not isinstance(parsed, dict):
                self._send_config_response(request_id, False, error="tuxd-win.conf must contain a YAML mapping")
                return

            device = parsed.get("device") if isinstance(parsed.get("device"), dict) else {}
            ha = parsed.get("home-assistant") if isinstance(parsed.get("home-assistant"), dict) else {}
            if not str(device.get("name") or "").strip():
                self._send_config_response(request_id, False, error="device.name must be set")
                return
            if not str(ha.get("url") or "").strip():
                self._send_config_response(request_id, False, error="home-assistant.url must be set")
                return

            with _CONFIG_LOCK:
                if os.path.exists(_CONFIG_FILE):
                    with open(_CONFIG_FILE, "r", encoding="utf-8") as src, open(_CONFIG_FILE + ".bak", "w", encoding="utf-8", newline="") as dst:
                        dst.write(src.read())
                self._write_config(content)
            self._send_config_response(request_id, True)
        except Exception as e:
            self._send_config_response(request_id, False, error=str(e))

    @staticmethod
    def _write_config(text):
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=os.path.dirname(os.path.abspath(_CONFIG_FILE)), prefix=".tuxd-win.conf.", delete=False
        ) as tmp:
            tmp.write(text.replace("\r\n", "\n"))
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            for attempt in range(5):
                try:
                    os.replace(tmp.name, _CONFIG_FILE)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.2)
        except OSError:
            os.unlink(tmp.name)
            raise

    def _set_password_hash(self, password_hash):
        if password_hash and not is_password_hash(password_hash):
            raise ValueError("Not a password hash")
        self._set_conf_value("device", "password_hash", password_hash)

    def save_api_key(self, key):
        self._set_conf_value("home-assistant", "api_key", key)

    def _set_conf_value(self, section, key, value):
        with _CONFIG_LOCK:
            self._set_conf_value_locked(section, key, value)
        self.config.setdefault(section, {})[key] = value

    def _set_conf_value_locked(self, section, key, value):
        with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
            text = f.read()
        head = re.search(rf"^{re.escape(section)}:[ \t]*(#.*)?$", text, flags=re.M)
        if not head:
            raise ValueError(f"No {section}: section in {_CONFIG_FILE}")
        end = re.search(r"^[^\s#]", text[head.end():], flags=re.M)
        body_end = head.end() + (end.start() if end else len(text) - head.end())
        body = text[head.end():body_end]
        line = f'  {key}: "{value}"'
        pattern = rf"^  {re.escape(key)}:.*$"
        if re.search(pattern, body, flags=re.M):
            body = re.sub(pattern, lambda _m: line, body, count=1, flags=re.M)
        else:
            body = "\n" + line + body
        text = text[:head.end()] + body + text[body_end:]
        self._write_config(text)
        self._config_own_write_mtime = os.path.getmtime(_CONFIG_FILE)

    def _send_config_response(self, request_id, ok, content=None, error=None, auth=None):
        sender = getattr(self, "_send_wait", None)
        if not callable(sender):
            return
        message = {"type": "config_response", "request_id": request_id, "ok": bool(ok)}
        if content is not None:
            message["content"] = content
        if error:
            message["error"] = error[:500]
        if auth:
            message["auth"] = auth
        sender(message, timeout=5.0)

    def config_file_watch_loop(self):
        def _mtime():
            try:
                return os.path.getmtime(_CONFIG_FILE)
            except OSError:
                return None

        last = _mtime()
        while not self._stop_event.is_set():
            self._stop_event.wait(timeout=2.0)
            if self._stop_event.is_set():
                return
            with _CONFIG_LOCK:
                current = _mtime()
                own = getattr(self, "_config_own_write_mtime", None)
            if current is not None and current != last:
                last = current
                if current != own:
                    self._hard_restart()
