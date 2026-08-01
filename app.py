#!/usr/bin/env python3
"""
API Proxy — Universal
"""

import json, sys, os, time, uuid, threading, secrets, string, re, shlex, socket
from pathlib import Path

try:
    import requests as req_lib
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"])
    import requests as req_lib

try:
    from flask import Flask, request as flask_req, jsonify, Response, stream_with_context
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "flask"])
    from flask import Flask, request as flask_req, jsonify, Response, stream_with_context

import tkinter as tk
from tkinter import ttk, messagebox

APP_DIR = Path(__file__).parent
DATA_FILE = APP_DIR / "endpoints.json"
KEYS_FILE = APP_DIR / "api_keys.json"


def load_json(p, d=None):
    if p.exists():
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return d if d is not None else {}


def save_json(p, d):
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def gen_key():
    return "sk-" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(48))


def get_lan_ip():
    return "127.0.0.1"


# ══════════════════════════════════════════════════════════════════════
#  UNICODE + FORMAT
# ══════════════════════════════════════════════════════════════════════

def decode_unicode_escapes(text):
    if not isinstance(text, str):
        return text
    def surr(m):
        h, l = int(m.group(1), 16), int(m.group(2), 16)
        if 0xD800 <= h <= 0xDBFF and 0xDC00 <= l <= 0xDFFF:
            try: return chr(((h - 0xD800) << 10) + (l - 0xDC00) + 0x10000)
            except: return m.group(0)
        return m.group(0)
    result = re.sub(r'\\u([Dd][89abAB][0-9a-fA-F]{2})\\u([Dd][c-fC-F][0-9a-fA-F]{2})', surr, text)
    def hexr(m):
        try: return chr(int(m.group(1), 16))
        except: return m.group(0)
    return re.sub(r'\\u([0-9a-fA-F]{4})', hexr, result)


def deep_decode(obj):
    if isinstance(obj, str): return decode_unicode_escapes(obj)
    if isinstance(obj, dict): return {deep_decode(k): deep_decode(v) for k, v in obj.items()}
    if isinstance(obj, list): return [deep_decode(i) for i in obj]
    return obj


def extract_content(data):
    if isinstance(data, str):
        # Пробуем распарсить строку как JSON
        try:
            parsed = json.loads(data)
            if isinstance(parsed, dict):
                return extract_content(parsed)
        except Exception:
            pass
        return data
    if not isinstance(data, dict): return str(data)
    if "content" in data and isinstance(data["content"], list):
        parts = [b.get("text", "") if isinstance(b, dict) else str(b) for b in data["content"]]
        return "\n".join(p for p in parts if p)
    if "content" in data and isinstance(data["content"], str):
        return data["content"]
    if "choices" in data and data["choices"]:
        c = data["choices"][0]
        if "message" in c: return c["message"].get("content", "")
        if "text" in c: return c["text"]
    # data: {"data": "..."}
    if "data" in data and isinstance(data["data"], str):
        return data["data"]
    for k in ("text", "response", "result", "output", "answer", "message"):
        if k in data:
            v = data[k]
            if isinstance(v, str): return v
            if isinstance(v, dict): return extract_content(v)
    return json.dumps(data, ensure_ascii=False)


def to_openai(content, model):
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def to_anthropic(content, model):
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": content}],
        "model": model,
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


# ══════════════════════════════════════════════════════════════════════
#  CURL MODIFIER
# ══════════════════════════════════════════════════════════════════════

def modify_curl(curl_template, model_pos, msg_pos, new_model, new_messages):
    import re as _re
    m = _re.search(r'-d\s+"(.+)"', curl_template)
    if m:
        raw = m.group(1).replace('\\"', '"').replace('\\\\', '\\')
        try:
            body = json.loads(raw)
            if new_model:
                body["model"] = new_model
            if new_messages is not None:
                body["messages"] = new_messages
            new_body = json.dumps(body, ensure_ascii=False)
            new_body_escaped = new_body.replace('\\', '\\\\').replace('"', '\\"')
            return curl_template[:m.start(1)] + new_body_escaped + curl_template[m.end(1):]
        except Exception:
            pass

    parts = list(curl_template)
    reps = []

    def norm_pos(p):
        if not p: return None
        if isinstance(p, (list, tuple)) and len(p) == 2:
            return (int(p[0]), int(p[1]))
        return None

    mp = norm_pos(model_pos)
    mgp = norm_pos(msg_pos)

    if mgp:
        s, e = mgp
        chunk = "".join(parts[s:e])
        vs = s
        ci = chunk.find(":")
        if ci >= 0:
            vs = s + ci + 1
            while vs < e and parts[vs] in " \t": vs += 1
        reps.append((vs, e, json.dumps(new_messages, ensure_ascii=False)))

    if mp:
        s, e = mp
        chunk = "".join(parts[s:e])
        vs = s
        ci = chunk.find(":")
        if ci >= 0:
            vs = s + ci + 1
            while vs < e and parts[vs] in " \t": vs += 1
        reps.append((vs, e, json.dumps(new_model, ensure_ascii=False)))

    reps.sort(key=lambda x: x[0], reverse=True)
    for s, e, v in reps:
        if s < len(parts) and e <= len(parts):
            parts[s:e] = list(v)
    return "".join(parts)


# ══════════════════════════════════════════════════════════════════════
#  SERVER — правильный restart через daemon thread + socket check
# ══════════════════════════════════════════════════════════════════════

class Server:
    def __init__(self):
        self.running = False
        self.thread = None
        self.endpoints = []
        self.keys = []
        self.log_cb = None
        self.output_format = "openai"
        self._host = "127.0.0.1"
        self._port = 8080
        self.app = None
        self._server_ref = None  # werkzeug server ref для остановки

    def log(self, m, l="INFO"):
        if self.log_cb:
            self.log_cb(m, l)

    def reload(self, endpoints, keys, output_format=None):
        self.endpoints = endpoints
        self.keys = keys
        if output_format is not None:
            self.output_format = output_format

    def _create_app(self):
        app = Flask("proxy")
        app.json.ensure_ascii = False

        @app.before_request
        def auth():
            # Публичные роуты — без ключа
            public = flask_req.path in ("/", "/health") or \
                     flask_req.path.endswith("/models") or \
                     flask_req.method == "OPTIONS"
            if public:
                return None
            k = flask_req.headers.get("Authorization", "").replace("Bearer ", "").strip()
            if not k:
                return jsonify({"error": "Требуется Authorization: Bearer sk-..."}), 401
            if k not in self.keys:
                return jsonify({"error": "Неверный ключ"}), 403
            return None

        @app.route("/", methods=["GET"])
        def idx():
            avail = []
            for e in self.endpoints:
                if e.get("enabled", True):
                    for m in e.get("models", []):
                        avail.append(m["name"])
            return jsonify({
                "status": "ok",
                "format": self.output_format,
                "available_models": avail,
                "keys_count": len(self.keys),
            })

        @app.route("/health", methods=["GET"])
        def hlth():
            return jsonify({"status": "running"})

        @app.route("/v1/models", methods=["GET"])
        @app.route("/api/v1/models", methods=["GET"])
        @app.route("/openai/v1/models", methods=["GET"])
        def list_models():
            data = []
            for ep in self.endpoints:
                if not ep.get("enabled", True): continue
                for m in ep.get("models", []):
                    data.append({"id": m["name"], "object": "model", "owned_by": ep["name"]})
            return jsonify({"object": "list", "data": data})

        @app.route("/v1/chat/completions", methods=["POST"])
        @app.route("/api/v1/chat/completions", methods=["POST"])
        @app.route("/openai/v1/chat/completions", methods=["POST"])
        def chat():
            body = flask_req.get_json(force=True)
            if not body:
                return jsonify({"error": "JSON required"}), 400
            model = body.get("model", "")
            messages = body.get("messages", [])
            if not model:
                return jsonify({"error": "'model' required"}), 400

            ep = None
            backend_model = None
            for e in self.endpoints:
                if not e.get("enabled", True): continue
                for m in e.get("models", []):
                    if m["name"] == model:
                        ep = e
                        backend_model = m.get("backend_model", model)
                        break
                if ep: break

            if not ep:
                avail = []
                for e in self.endpoints:
                    if e.get("enabled", True):
                        for m in e.get("models", []):
                            avail.append(m["name"])
                self.log(f"✗ Модель '{model}' не найдена. Доступные: {avail}", "ERROR")
                return jsonify({
                    "error": f"Модель '{model}' не найдена",
                    "available_models": avail,
                }), 404

            self.log(f"→ {model} → {backend_model} ({ep['name']})")

            curl_tpl = ep.get("curl_template", "")
            model_pos = ep.get("model_pos", [])
            msg_pos = ep.get("msg_pos", [])

            new_curl = modify_curl(curl_tpl, model_pos, msg_pos, backend_model, messages)

            self.log(f"  curl: {new_curl}", "INFO")

            try:
                parts = shlex.split(new_curl.replace("\\\n", " "))
            except Exception:
                return jsonify({"error": "Bad curl template"}), 500

            url = ""
            method = "POST"
            headers = {}
            data = None
            i = 0
            while i < len(parts):
                p = parts[i]
                if p in ("-X", "--request") and i + 1 < len(parts):
                    i += 1; method = parts[i].upper()
                elif p in ("-H", "--header") and i + 1 < len(parts):
                    i += 1
                    if ":" in parts[i]:
                        k, v = parts[i].split(":", 1)
                        headers[k.strip()] = v.strip()
                elif p in ("-d", "--data", "--data-raw", "--data-binary") and i + 1 < len(parts):
                    i += 1; data = parts[i]
                elif p.startswith("http"):
                    url = p
                i += 1

            if not url:
                return jsonify({"error": "URL not found in template"}), 500

            stream = body.get("stream", False)
            self.log(f"  stream={stream}", "INFO")
            try:
                kw = {"method": method, "url": url, "headers": headers, "timeout": 300}
                if data:
                    try: kw["json"] = json.loads(data)
                    except: kw["data"] = data
                if stream:
                    kw["stream"] = True
                resp = req_lib.request(**kw)
            except req_lib.RequestException as e:
                self.log(f"✗ {e}", "ERROR")
                return jsonify({"error": str(e)}), 502

            if resp.status_code != 200:
                self.log(f"✗ Backend {resp.status_code}", "ERROR")
                return jsonify({"error": f"Backend {resp.status_code}", "body": resp.text[:500]}), resp.status_code

            ct = resp.headers.get("content-type", "")

            if stream and "text/event-stream" in ct:
                def gen():
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        decoded = decode_unicode_escapes(line.decode("utf-8", errors="replace"))
                        if decoded.startswith("data: "):
                            payload = decoded[6:]
                            if payload.strip() == "[DONE]":
                                yield "data: [DONE]\n\n"
                                continue
                            try:
                                chunk = json.loads(payload)
                                chunk_content = extract_content(chunk)
                                if chunk_content:
                                    oai_chunk = {
                                        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                        "object": "chat.completion.chunk",
                                        "created": int(time.time()),
                                        "model": body.get("model", ""),
                                        "choices": [{"index": 0, "delta": {"content": chunk_content}, "finish_reason": None}]
                                    }
                                    yield f"data: {json.dumps(oai_chunk, ensure_ascii=False)}\n\n"
                            except Exception:
                                yield decoded + "\n\n"
                        else:
                            try:
                                chunk = json.loads(decoded)
                                chunk_content = extract_content(chunk)
                                if chunk_content:
                                    oai_chunk = {
                                        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                        "object": "chat.completion.chunk",
                                        "created": int(time.time()),
                                        "model": body.get("model", ""),
                                        "choices": [{"index": 0, "delta": {"content": chunk_content}, "finish_reason": None}]
                                    }
                                    yield f"data: {json.dumps(oai_chunk, ensure_ascii=False)}\n\n"
                            except Exception:
                                yield f"data: {decoded}\n\n"
                    yield "data: [DONE]\n\n"
                return Response(stream_with_context(gen()), content_type="text/event-stream",
                                headers={"Cache-Control": "no-cache"})

            if stream:
                try:
                    full = resp.json()
                    full = deep_decode(full)
                    content = extract_content(full)
                    oai = {
                        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": body.get("model", ""),
                        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}]
                    }
                    return Response(
                        f"data: {json.dumps(oai, ensure_ascii=False)}\n\ndata: [DONE]\n\n",
                        content_type="text/event-stream",
                        headers={"Cache-Control": "no-cache"})
                except Exception:
                    pass

            try:
                data_r = resp.json()
            except Exception:
                data_r = resp.text

            data_r = deep_decode(data_r)
            content = extract_content(data_r)

            if self.output_format == "anthropic":
                result = to_anthropic(content, model)
            else:
                result = to_openai(content, model)

            self.log(f"  ← {len(content)} chars, output={self.output_format}", "OK")
            self.log(f"  ← resp: {json.dumps(result, ensure_ascii=False)[:300]}", "INFO")
            return jsonify(result)

        @app.errorhandler(404)
        def not_found(e):
            return jsonify({"error": "Not found", "available": ["/", "/v1/models", "/v1/chat/completions"]}), 404

        @app.errorhandler(405)
        def method_not_allowed(e):
            return jsonify({"error": "Method not allowed"}), 405

        return app

    def start(self, host, port):
        if self.running:
            self.stop()
            time.sleep(0.5)

        self._host = host
        self._port = port
        self.app = self._create_app()
        self.running = True

        def run():
            try:
                from werkzeug.serving import make_server
                srv = make_server(host, port, self.app)
                self._server_ref = srv
                srv.serve_forever()
            except OSError as e:
                self.log(f"✗ {e}", "ERROR")
                self.running = False
            except Exception as e:
                self.log(f"✗ {e}", "ERROR")
                self.running = False

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

        # Ждём пока сервер поднимется
        for _ in range(30):
            time.sleep(0.1)
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1)
                s.connect((host, port))
                s.close()
                break
            except Exception:
                pass

        self.log(f"● http://{host}:{port} [{self.output_format}]", "OK")

    def stop(self):
        if not self.running:
            return
        self.running = False
        # Останавливаем werkzeug server
        if self._server_ref:
            try:
                self._server_ref.shutdown()
            except Exception:
                pass
            self._server_ref = None
        self.log("● Стоп")


# ══════════════════════════════════════════════════════════════════════
#  GUI
# ══════════════════════════════════════════════════════════════════════

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("API Proxy")
        self.geometry("1060x730")
        self.minsize(900, 600)
        self.configure(bg="#1e1e2e")

        self.endpoints = load_json(DATA_FILE, [])
        self.keys = load_json(KEYS_FILE, {})
        self.server = Server()
        self.server.log_cb = self._log

        self._sel_model_pos = None
        self._sel_msg_pos = None

        self._theme()
        self._ui()
        self._refresh_all()
        self.protocol("WM_DELETE_WINDOW", self._quit)

    def _theme(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        BG = "#1e1e2e"; BG2 = "#313244"; FG = "#cdd6f4"; AC = "#89b4fa"
        GR = "#a6e3a1"; RD = "#f38ba8"; OR = "#fab387"
        s.configure(".", background=BG, foreground=FG, fieldbackground=BG2, borderwidth=0)
        s.configure("TFrame", background=BG)
        s.configure("TLabel", background=BG, foreground=FG, font=("SF Pro Display", 11))
        s.configure("TButton", background=AC, foreground="#1e1e2e", font=("SF Pro Display", 11, "bold"), padding=(10, 5))
        s.map("TButton", background=[("active", "#74c7ec")])
        s.configure("Gr.TButton", background=GR, foreground="#1e1e2e")
        s.map("Gr.TButton", background=[("active", "#94e2d5")])
        s.configure("Rd.TButton", background=RD, foreground="#1e1e2e")
        s.map("Rd.TButton", background=[("active", "#eba0ac")])
        s.configure("Or.TButton", background=OR, foreground="#1e1e2e")
        s.map("Or.TButton", background=[("active", "#f97316")])
        s.configure("TNotebook", background=BG)
        s.configure("TNotebook.Tab", background=BG2, foreground=FG, padding=(12, 5), font=("SF Pro Display", 10))
        s.map("TNotebook.Tab", background=[("selected", AC)], foreground=[("selected", "#1e1e2e")])
        s.configure("Treeview", background=BG2, foreground=FG, fieldbackground=BG2, rowheight=28, font=("SF Mono", 10))
        s.configure("Treeview.Heading", background=BG, foreground=AC, font=("SF Pro Display", 10, "bold"))
        s.map("Treeview", background=[("selected", "#45475a")])
        s.configure("TLabelframe", background=BG, foreground=AC)
        s.configure("TLabelframe.Label", background=BG, foreground=AC)
        s.configure("TEntry", fieldbackground=BG2, foreground=FG, insertcolor=FG)

    def _ui(self):
        # ── Верхняя панель ───────────────────────────────────
        top = ttk.Frame(self)
        top.pack(fill="x", padx=10, pady=(10, 0))

        self.st = tk.StringVar(value="● Стоп")
        ttk.Label(top, textvariable=self.st, font=("SF Pro Display", 13, "bold")).pack(side="left")

        # Формат
        fmt_f = ttk.Frame(top)
        fmt_f.pack(side="left", padx=(20, 0))
        ttk.Label(fmt_f, text="Формат:").pack(side="left")
        self.global_fmt = tk.StringVar(value="openai")
        ttk.Radiobutton(fmt_f, text="OpenAI", variable=self.global_fmt, value="openai").pack(side="left", padx=2)
        ttk.Radiobutton(fmt_f, text="Anthropic", variable=self.global_fmt, value="anthropic").pack(side="left", padx=2)

        # Порт
        port_f = ttk.Frame(top)
        port_f.pack(side="left", padx=(20, 0))
        ttk.Label(port_f, text="Порт:").pack(side="left")
        self.port_var = tk.StringVar(value="8080")
        ttk.Entry(port_f, textvariable=self.port_var, width=6).pack(side="left", padx=4)

        ttk.Button(top, text="▶ Старт", style="Gr.TButton", command=self._start).pack(side="right", padx=(4, 0))
        ttk.Button(top, text="■ Стоп", style="Rd.TButton", command=self._stop).pack(side="right", padx=(4, 0))

        # ── Вкладки ──────────────────────────────────────────
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=10)

        self._tab_curl()
        self._tab_list()
        self._tab_keys()
        self._tab_logs()
        self._tab_docs()

    # ════════════════════════════════════════════════════════════
    #  ВКЛАДКА: ДОБАВИТЬ CURL
    # ════════════════════════════════════════════════════════════
    def _tab_curl(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="  Добавить curl  ")

        tk.Label(f, text="1. Вставьте curl   2. Выделите где модель   3. Выделите где сообщение   4. Сохраните",
                 fg="#a6adc8", bg="#1e1e2e", font=("SF Pro Display", 10)).pack(anchor="w", padx=8, pady=(8, 0))

        cf = ttk.LabelFrame(f, text="curl-команда", padding=4)
        cf.pack(fill="x", padx=8, pady=6)

        self.curl_box = tk.Text(cf, bg="#181825", fg="#cdd6f4", insertbackground="#cdd6f4",
                                font=("SF Mono", 10), wrap="word", height=7, relief="flat",
                                selectbackground="#585b70", undo=True)
        self.curl_box.pack(fill="x")
        self.curl_box.bind("<<Selection>>", self._on_select)
        self.curl_box.tag_configure("mark_model", background="#7c3f00", foreground="#fab387")
        self.curl_box.tag_configure("mark_msg", background="#1a4d2e", foreground="#a6e3a1")

        bf = ttk.Frame(f)
        bf.pack(fill="x", padx=8, pady=4)
        ttk.Label(bf, text="Выделите текст → нажмите:").pack(side="left")
        ttk.Button(bf, text="📌 Это МОДЕЛЬ", style="Or.TButton",
                   command=lambda: self._mark("model")).pack(side="left", padx=8)
        ttk.Button(bf, text="💬 Это СООБЩЕНИЕ", style="Gr.TButton",
                   command=lambda: self._mark("message")).pack(side="left", padx=4)
        ttk.Button(bf, text="Очистить", command=self._clear_marks).pack(side="left", padx=4)

        self.mark_status = tk.StringVar(value="Ничего не выделено")
        ttk.Label(f, textvariable=self.mark_status, foreground="#a6adc8").pack(anchor="w", padx=12)

        sf = ttk.LabelFrame(f, text="Сохранение эндпоинта", padding=8)
        sf.pack(fill="x", padx=8, pady=(0, 6))

        r1 = ttk.Frame(sf)
        r1.pack(fill="x", pady=2)
        ttk.Label(r1, text="Имя эндпоинта:", width=18).pack(side="left")
        self.ep_name_var = tk.StringVar()
        ttk.Entry(r1, textvariable=self.ep_name_var, width=30).pack(side="left", padx=4)

        ttk.Button(sf, text="💾 Сохранить", style="Gr.TButton",
                   command=self._save_ep).pack(anchor="w", pady=(6, 0))

    def _on_select(self, event=None):
        try:
            sel = self.curl_box.tag_ranges("sel")
            if sel:
                t = self.curl_box.get(sel[0], sel[1])[:60]
                self.mark_status.set(f"Выделено: «{t}»")
        except Exception:
            pass

    def _mark(self, kind):
        try:
            sel = self.curl_box.tag_ranges("sel")
            if not sel:
                messagebox.showwarning("Нет выделения", "Выделите текст в curl!")
                return
            start, end = sel[0], sel[1]
            text = self.curl_box.get(start, end)
            if not text.strip():
                messagebox.showwarning("Пусто", "Выделите текст!")
                return

            self.curl_box.tag_remove("mark_model", "1.0", "end")
            self.curl_box.tag_remove("mark_msg", "1.0", "end")

            tag = "mark_model" if kind == "model" else "mark_msg"
            self.curl_box.tag_add(tag, start, end)

            pos_s = len(self.curl_box.get("1.0", start))
            pos_e = len(self.curl_box.get("1.0", end))

            if kind == "model":
                self._sel_model_pos = (pos_s, pos_e)
                self.mark_status.set(f"✓ МОДЕЛЬ: «{text}»")
            else:
                self._sel_msg_pos = (pos_s, pos_e)
                self.mark_status.set(f"✓ СООБЩЕНИЕ: «{text[:50]}{'...' if len(text) > 50 else ''}»")
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))

    def _clear_marks(self):
        self.curl_box.tag_remove("mark_model", "1.0", "end")
        self.curl_box.tag_remove("mark_msg", "1.0", "end")
        self._sel_model_pos = None
        self._sel_msg_pos = None
        self.mark_status.set("Очищено")

    def _save_ep(self):
        name = self.ep_name_var.get().strip()
        if not name:
            messagebox.showwarning("Ошибка", "Введите имя эндпоинта"); return
        if not self._sel_msg_pos:
            messagebox.showwarning("Ошибка", "Выделите где СООБЩЕНИЕ"); return

        curl = self.curl_box.get("1.0", "end").strip()
        if not curl:
            messagebox.showwarning("Ошибка", "Вставьте curl"); return

        for i, ep in enumerate(self.endpoints):
            if ep.get("name") == name:
                if not messagebox.askyesno("Дубликат", f"Эндпоинт '{name}' уже есть. Перезаписать?"):
                    return
                self.endpoints.pop(i)
                break

        ep = {
            "name": name,
            "enabled": True,
            "curl_template": curl,
            "model_pos": list(self._sel_model_pos) if self._sel_model_pos else [],
            "msg_pos": list(self._sel_msg_pos),
            "models": [],
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.endpoints.append(ep)
        save_json(DATA_FILE, self.endpoints)
        self.server.reload(self.endpoints, self.keys)
        self._refresh_all()

        if self._sel_model_pos:
            self._log(f"✓ Эндпоинт '{name}' создан (модель + сообщение)", "OK")
            self._add_model_to_ep(len(self.endpoints) - 1)
        else:
            self._log(f"✓ Эндпоинт '{name}' создан (без выделения модели — фиксированная)", "OK")
        self.curl_box.delete("1.0", "end")
        self._clear_marks()
        self.ep_name_var.set("")

    def _add_model_to_ep(self, ep_idx):
        ep = self.endpoints[ep_idx]
        d = tk.Toplevel(self)
        d.title(f"Добавить модель в «{ep['name']}»")
        d.geometry("460x180")
        d.configure(bg="#1e1e2e")
        d.transient(self)
        d.grab_set()

        pad = {"padx": 10, "pady": 4}
        ttk.Label(d, text="Локальное имя модели (как клиент будет звать):").pack(anchor="w", **pad)
        name_var = tk.StringVar()
        ttk.Entry(d, textvariable=name_var, width=40).pack(fill="x", **pad)
        ttk.Label(d, text=f"(автоматически станет «{ep['name']}/ваше_имя»)", foreground="#6c7086").pack(anchor="w", padx=10)

        ttk.Label(d, text="Что подставится в curl вместо выделенной модели:").pack(anchor="w", **pad)
        backend_var = tk.StringVar()
        ttk.Entry(d, textvariable=backend_var, width=40).pack(fill="x", **pad)
        ttk.Label(d, text="(если одно и то же — оставьте пустым)", foreground="#6c7086").pack(anchor="w", padx=10)

        def ok():
            n = name_var.get().strip()
            b = backend_var.get().strip() or n
            if not n:
                messagebox.showwarning("Ошибка", "Введите имя модели", parent=d); return
            # Автоприставка: endpoint_name/model_name
            ep_prefix = ep["name"] + "/"
            if not n.startswith(ep_prefix):
                n = ep_prefix + n
            for m in ep.get("models", []):
                if m["name"] == n:
                    messagebox.showwarning("Дубликат", f"Модель '{n}' уже есть", parent=d); return
            ep.setdefault("models", []).append({"name": n, "backend_model": b})
            save_json(DATA_FILE, self.endpoints)
            self.server.reload(self.endpoints, self.keys)
            self._refresh_all()
            self._log(f"  + {n} → {b}", "OK")
            d.destroy()

        bf = ttk.Frame(d)
        bf.pack(fill="x", pady=10)
        ttk.Button(bf, text="Добавить", style="Gr.TButton", command=ok).pack(side="right", padx=10)
        ttk.Button(bf, text="Отмена", command=d.destroy).pack(side="right")
        name_var.focus_set()
        d.bind("<Return>", lambda e: ok())

    # ════════════════════════════════════════════════════════════
    #  ВКЛАДКА: ЭНДПОИНТЫ
    # ════════════════════════════════════════════════════════════
    def _tab_list(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="  Эндпоинты  ")

        tb = ttk.Frame(f)
        tb.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Button(tb, text="＋ Модель", style="Gr.TButton",
                   command=self._add_model_dialog).pack(side="left")
        ttk.Button(tb, text="Удалить эндпоинт", style="Rd.TButton",
                   command=self._del_ep).pack(side="left", padx=4)
        ttk.Button(tb, text="Вкл/Выкл", command=self._toggle_ep).pack(side="left", padx=4)
        ttk.Button(tb, text="curl", command=self._view_curl).pack(side="left", padx=4)
        ttk.Button(tb, text="Удалить модель", style="Rd.TButton",
                   command=self._del_model).pack(side="left", padx=4)

        ttk.Label(f, text="Эндпоинты:", foreground="#89b4fa").pack(anchor="w", padx=8)
        cols = ("name", "models_count", "enabled", "created")
        self.tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse", height=4)
        self.tree.heading("name", text="Имя")
        self.tree.heading("models_count", text="Моделей")
        self.tree.heading("enabled", text="Вкл")
        self.tree.heading("created", text="Создан")
        self.tree.column("name", width=200)
        self.tree.column("models_count", width=80, anchor="center")
        self.tree.column("enabled", width=50, anchor="center")
        self.tree.column("created", width=150)
        self.tree.pack(fill="x", padx=8, pady=(0, 4))

        ttk.Label(f, text="Модели:", foreground="#a6e3a1").pack(anchor="w", padx=8, pady=(4, 0))
        cols2 = ("ep", "name", "backend")
        self.mtree = ttk.Treeview(f, columns=cols2, show="headings", selectmode="browse")
        self.mtree.heading("ep", text="Эндпоинт")
        self.mtree.heading("name", text="Модель")
        self.mtree.heading("backend", text="Бэкенд")
        self.mtree.column("ep", width=180)
        self.mtree.column("name", width=250)
        self.mtree.column("backend", width=350)
        self.mtree.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    def _add_model_dialog(self):
        if not self.endpoints:
            messagebox.showwarning("Нет эндпоинтов", "Сначала добавьте эндпоинт"); return
        d = tk.Toplevel(self)
        d.title("Добавить модель")
        d.geometry("400x170")
        d.configure(bg="#1e1e2e")
        d.transient(self)
        d.grab_set()

        ttk.Label(d, text="Эндпоинт:").pack(anchor="w", padx=10, pady=(10, 2))
        ep_var = tk.StringVar()
        ep_names = [e["name"] for e in self.endpoints]
        cb = ttk.Combobox(d, textvariable=ep_var, values=ep_names, state="readonly")
        cb.pack(fill="x", padx=10)
        if ep_names: cb.current(0)

        ttk.Label(d, text="Имя модели:").pack(anchor="w", padx=10, pady=2)
        model_var = tk.StringVar()
        ttk.Entry(d, textvariable=model_var, width=35).pack(fill="x", padx=10)
        ttk.Label(d, text="(автоприставка «эンドпоинт/»)", foreground="#6c7086").pack(anchor="w", padx=10)

        ttk.Label(d, text="Бэкенд модель (в curl):").pack(anchor="w", padx=10, pady=2)
        be_var = tk.StringVar()
        ttk.Entry(d, textvariable=be_var, width=35).pack(fill="x", padx=10)

        def ok():
            en = ep_var.get()
            mn = model_var.get().strip()
            bv = be_var.get().strip() or mn
            if not en or not mn:
                messagebox.showwarning("Ошибка", "Заполните все поля", parent=d); return
            # Автоприставка
            if not mn.startswith(en + "/"):
                mn = en + "/" + mn
            for ep in self.endpoints:
                if ep["name"] == en:
                    for m in ep.get("models", []):
                        if m["name"] == mn:
                            messagebox.showwarning("Дубликат", "Модель уже есть", parent=d); return
                    ep.setdefault("models", []).append({"name": mn, "backend_model": bv})
                    break
            save_json(DATA_FILE, self.endpoints)
            self.server.reload(self.endpoints, self.keys)
            self._refresh_all()
            self._log(f"  + {mn} → {bv}", "OK")
            d.destroy()

        bf = ttk.Frame(d)
        bf.pack(fill="x", pady=8)
        ttk.Button(bf, text="Добавить", style="Gr.TButton", command=ok).pack(side="right", padx=10)
        ttk.Button(bf, text="Отмена", command=d.destroy).pack(side="right")
        cb.focus_set()
        d.bind("<Return>", lambda e: ok())

    def _del_ep(self):
        s = self.tree.selection()
        if not s: return
        name = self.tree.item(s[0], "values")[0]
        if not messagebox.askyesno("Удалить?", f"Эндпоинт '{name}'?"): return
        self.endpoints = [e for e in self.endpoints if e.get("name") != name]
        save_json(DATA_FILE, self.endpoints)
        self.server.reload(self.endpoints, self.keys)
        self._refresh_all()

    def _toggle_ep(self):
        s = self.tree.selection()
        if not s: return
        name = self.tree.item(s[0], "values")[0]
        for ep in self.endpoints:
            if ep.get("name") == name:
                ep["enabled"] = not ep.get("enabled", True)
                break
        save_json(DATA_FILE, self.endpoints)
        self.server.reload(self.endpoints, self.keys)
        self._refresh_all()

    def _del_model(self):
        s = self.mtree.selection()
        if not s: return
        vals = self.mtree.item(s[0], "values")
        ep_name, model_name = vals[0], vals[1]
        if not messagebox.askyesno("Удалить?", f"Модель '{model_name}'?"): return
        for ep in self.endpoints:
            if ep.get("name") == ep_name:
                ep["models"] = [m for m in ep.get("models", []) if m["name"] != model_name]
                break
        save_json(DATA_FILE, self.endpoints)
        self.server.reload(self.endpoints, self.keys)
        self._refresh_all()

    def _view_curl(self):
        s = self.tree.selection()
        if not s: return
        name = self.tree.item(s[0], "values")[0]
        for ep in self.endpoints:
            if ep.get("name") != name: continue
            d = tk.Toplevel(self)
            d.title(f"curl — {name}")
            d.geometry("750x420")
            d.configure(bg="#1e1e2e")
            txt = tk.Text(d, bg="#181825", fg="#cdd6f4", font=("SF Mono", 10), wrap="word", relief="flat")
            txt.pack(fill="both", expand=True, padx=8, pady=8)
            curl = ep.get("curl_template", "")
            txt.insert("1.0", curl)

            def pos_to_idx(ct, pos):
                b = ct[:pos]
                ln = b.count("\n") + 1
                cl = pos - b.rfind("\n") - 1 if "\n" in b else pos
                return f"{ln}.{cl}"

            if ep.get("model_pos"):
                ms, me = ep["model_pos"]
                txt.tag_configure("hm", background="#7c3f00", foreground="#fab387")
                txt.tag_add("hm", pos_to_idx(curl, ms), pos_to_idx(curl, me))
            if ep.get("msg_pos"):
                ms, me = ep["msg_pos"]
                txt.tag_configure("hmsg", background="#1a4d2e", foreground="#a6e3a1")
                txt.tag_add("hmsg", pos_to_idx(curl, ms), pos_to_idx(curl, me))
            txt.configure(state="disabled")
            break

    # ════════════════════════════════════════════════════════════
    #  ВКЛАДКА: API КЛЮЧИ
    # ════════════════════════════════════════════════════════════
    def _tab_keys(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="  API Ключи  ")

        ttk.Label(f, text="Заголовок: Authorization: Bearer <ключ>",
                  foreground="#a6adc8").pack(padx=8, anchor="w", pady=(8, 0))

        tb = ttk.Frame(f)
        tb.pack(fill="x", padx=8, pady=6)
        ttk.Button(tb, text="＋ Выпустить", style="Gr.TButton",
                   command=self._gen_key).pack(side="left")
        ttk.Button(tb, text="📋 Копировать", command=self._copy_key).pack(side="left", padx=4)
        ttk.Button(tb, text="Удалить", style="Rd.TButton",
                   command=self._del_key).pack(side="left", padx=4)

        cols = ("key", "name", "created")
        self.ktree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        self.ktree.heading("key", text="Ключ")
        self.ktree.heading("name", text="Название")
        self.ktree.heading("created", text="Создан")
        self.ktree.column("key", width=420)
        self.ktree.column("name", width=200)
        self.ktree.column("created", width=140)
        self.ktree.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    def _gen_key(self):
        key = gen_key()
        self.keys[key] = {"name": "API Key", "created": time.strftime("%Y-%m-%d %H:%M:%S")}
        save_json(KEYS_FILE, self.keys)
        self.server.reload(self.endpoints, self.keys)
        self._refresh_all()
        self.clipboard_clear()
        self.clipboard_append(key)
        self._log(f"✓ Ключ создан и скопирован: {key[:30]}...", "OK")

    def _copy_key(self):
        s = self.ktree.selection()
        if not s:
            # Копируем последний созданный
            if self.keys:
                k = list(self.keys.keys())[-1]
                self.clipboard_clear()
                self.clipboard_append(k)
                self._log(f"📋 Скопировано: {k[:30]}...", "INFO")
            return
        k = self.ktree.item(s[0], "values")[0]
        self.clipboard_clear()
        self.clipboard_append(k)
        self._log(f"📋 Скопировано: {k[:30]}...", "INFO")

    def _del_key(self):
        s = self.ktree.selection()
        if not s: return
        k = self.ktree.item(s[0], "values")[0]
        if not messagebox.askyesno("Удалить?", f"Ключ {k[:20]}...?"): return
        self.keys.pop(k, None)
        save_json(KEYS_FILE, self.keys)
        self.server.reload(self.endpoints, self.keys)
        self._refresh_all()

    # ════════════════════════════════════════════════════════════
    #  ВКЛАДКА: ЛОГИ
    # ════════════════════════════════════════════════════════════
    def _tab_logs(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="  Логи  ")
        tb = ttk.Frame(f)
        tb.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Button(tb, text="Очистить", command=self._clear_logs).pack(side="left")
        self.log_w = tk.Text(f, bg="#181825", fg="#cdd6f4", font=("SF Mono", 10), wrap="word",
                             state="disabled", relief="flat", insertbackground="#cdd6f4")
        self.log_w.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.log_w.tag_configure("INFO", foreground="#89b4fa")
        self.log_w.tag_configure("ERROR", foreground="#f38ba8")
        self.log_w.tag_configure("OK", foreground="#a6e3a1")

    # ════════════════════════════════════════════════════════════
    #  ВКЛАДКА: ДОКУМЕНТАЦИЯ
    # ════════════════════════════════════════════════════════════
    def _tab_docs(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="  Справка  ")

        docs = """═══════════════════════════════════════════════════════════════
  API PROXY — КАК ПОЛЬЗОВАТЬСЯ
═══════════════════════════════════════════════════════════════

ШАГ 1: Добавить эндпоинт
─────────────────────────
  1. Вкладка «Добавить curl»
  2. Вставьте curl-команду (как получили от API)
  3. Выделите мышкой текст модели → нажмите «📌 Это МОДЕЛЬ»
  4. Выделите мышкой текст сообщения → нажмите «💬 Это СООБЩЕНИЕ»
  5. Впишите имя эндпоинта → «💾 Сохранить»
  6. Впишите имя модели (как клиент будет звать) → «Добавить»

  Пример curl:
  curl -k -X POST "https://api.example.com/chat" \\
    -H "Content-Type: application/json" \\
    -H "Authorization: Bearer TOKEN" \\
    -d '{"model":"gpt-4","messages":[{"role":"user","content":"Привет"}]}'

  Выделяете "gpt-4" → кнопка МОДЕЛЬ
  Выделяете [{"role":"user","content":"Привет"}] → кнопка СООБЩЕНИЕ

ШАГ 2: Выпустить API ключ
──────────────────────────
  Вкладка «API Ключи» → «＋ Выпустить»
  Ключ скопируется в буфер обмена (sk-xxxxxx...)

ШАГ 3: Запустить
────────────────
  Выберите формат ответа (OpenAI / Anthropic)
  Укажите порт
  Нажмите «▶ Старт»

ШАГ 4: Отправить запрос
────────────────────────
  curl -X POST http://127.0.0.1:8080/v1/chat/completions \\
    -H "Authorization: Bearer sk-ВАШ_КЛЮЧ" \\
    -H "Content-Type: application/json" \\
    -d '{"model":"имя_модели","messages":[{"role":"user","content":"Привет!"}]}'

  Или через OpenAI SDK:
  export OPENAI_API_BASE=http://127.0.0.1:8080/v1
  export OPENAI_API_KEY=sk-ВАШ_КЛЮЧ

═══════════════════════════════════════════════════════════════
  ФОРМАТЫ ОТВЕТА
═══════════════════════════════════════════════════════════════

  OpenAI:     {"choices": [{"message": {"content": "..."}}]}
  Anthropic:  {"content": [{"type": "text", "text": "..."}]}

  Ответы бэкенда конвертируются в выбранный формат.
  Unicode escape (\\u041f...) декодируется в нормальный текст.

═══════════════════════════════════════════════════════════════
  API МАРШРУТЫ
═══════════════════════════════════════════════════════════════

  GET  /                     — статус + список моделей
  GET  /v1/models            — список моделей (OpenAI format)
  GET  /health               — проверка здоровья
  POST /v1/chat/completions  — чат-запрос (OpenAI format)

═══════════════════════════════════════════════════════════════"""

        txt = tk.Text(f, bg="#181825", fg="#cdd6f4", font=("SF Mono", 10), wrap="word",
                      relief="flat", padx=16, pady=12)
        txt.pack(fill="both", expand=True, padx=8, pady=8)
        txt.insert("1.0", docs)
        txt.configure(state="disabled")

    # ── Общее ────────────────────────────────────────────────
    def _refresh_all(self):
        self.tree.delete(*self.tree.get_children())
        self.mtree.delete(*self.mtree.get_children())
        for ep in self.endpoints:
            mc = len(ep.get("models", []))
            en = "✓" if ep.get("enabled", True) else "✗"
            self.tree.insert("", "end", values=(ep.get("name", ""), mc, en, ep.get("created", "")))
            for m in ep.get("models", []):
                self.mtree.insert("", "end", values=(ep["name"], m["name"], m.get("backend_model", m["name"])))
        self.ktree.delete(*self.ktree.get_children())
        for k, v in self.keys.items():
            self.ktree.insert("", "end", values=(k, v.get("name", ""), v.get("created", "")))

    def _start(self):
        try:
            port = int(self.port_var.get())
        except ValueError:
            messagebox.showerror("Ошибка", "Порт должен быть числом"); return
        ip = get_lan_ip()
        self.server.reload(self.endpoints, self.keys, self.global_fmt.get())
        self.server.start(ip, port)
        fmt = self.global_fmt.get()
        self.st.set(f"● http://{ip}:{port}  [{fmt}]")
        self._log(f"● Сервер запущен: http://{ip}:{port}  формат: {fmt}", "OK")

    def _stop(self):
        self.server.stop()
        self.st.set("● Стоп")
        self._log("● Сервер остановлен")

    def _log(self, m, l="INFO"):
        def _i():
            self.log_w.configure(state="normal")
            self.log_w.insert("end", f"[{time.strftime('%H:%M:%S')}] {m}\n", l)
            self.log_w.see("end")
            self.log_w.configure(state="disabled")
        self.after(0, _i)

    def _clear_logs(self):
        self.log_w.configure(state="normal")
        self.log_w.delete("1.0", "end")
        self.log_w.configure(state="disabled")

    def _quit(self):
        self.server.stop()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
