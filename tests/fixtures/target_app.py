"""Local fixture site simulating a one-shot ticket booking flow."""
import base64

from fastapi import FastAPI, Header, HTTPException, WebSocket

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
)
TOKEN = "tok-fixed-12345"

HTML = """<!doctype html><html><body>
<h1>Fixture Tickets</h1>
<input id="combo" role="combobox" aria-label="City" placeholder="City">
<input id="name" placeholder="Name">
<input id="pw" type="password" placeholder="Password">
<select id="sel"><option value="a">Alpha</option><option value="b">Beta</option></select>
<button id="login">Login</button>
<button id="seats">Load seats</button>
<button id="order">Order A1</button>
<img src="/img/logo.png">
<pre id="out"></pre>
<script>
let token = null;
async function show(r){ document.getElementById('out').textContent += JSON.stringify(await r.json()) + '\\n'; }
document.getElementById('login').onclick = async () => {
  const r = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({user:'fan', password:'secret-pw-1'})});
  const d = await r.json(); token = d.token; window.__token = token; await show(new Response(JSON.stringify(d)));
};
document.getElementById('seats').onclick = async () => {
  const r = await fetch('/api/seats', {headers:{'Authorization':'Bearer '+token}});
  await show(r);
};
document.getElementById('order').onclick = async () => {
  const r = await fetch('/api/orders', {method:'POST', headers:{'Content-Type':'application/json','Authorization':'Bearer '+token}, body: JSON.stringify({seat:'A1'})});
  await show(r);
};
const ws = new WebSocket('ws://' + location.host + '/ws');
ws.onopen = () => ws.send('hello-ws');
</script></body></html>"""


def create_app() -> FastAPI:
    app = FastAPI()

    @app.get("/")
    def index():
        from fastapi.responses import HTMLResponse

        return HTMLResponse(HTML)

    @app.post("/api/login")
    def login(body: dict):
        if body.get("password") != "secret-pw-1":
            raise HTTPException(401, "bad password")
        return {"token": TOKEN, "expiresIn": 300}

    @app.get("/api/seats")
    def seats(authorization: str | None = Header(default=None)):
        if authorization != f"Bearer {TOKEN}":
            raise HTTPException(401, "missing token")
        return {"seats": ["A1", "A2", "B1"]}

    @app.post("/api/orders")
    def orders(body: dict, authorization: str | None = Header(default=None)):
        if authorization != f"Bearer {TOKEN}":
            raise HTTPException(401, "missing token")
        return {"orderId": "ORD-918273", "seat": body.get("seat"), "status": "confirmed"}

    @app.get("/api/slow")
    def slow(ms: int = 3000):
        import time as _t
        _t.sleep(ms / 1000)
        return {"slow": True}

    @app.get("/img/logo.png")
    def logo():
        from fastapi.responses import Response

        return Response(PNG_1PX, media_type="image/png")

    @app.websocket("/ws")
    async def ws(ws: WebSocket):
        await ws.accept()
        msg = await ws.receive_text()
        await ws.send_text("echo:" + msg)

    return app


app = create_app()
