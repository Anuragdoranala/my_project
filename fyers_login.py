import json
import os
import secrets
import sys
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from fyers_apiv3 import fyersModel

from fyers_market import IST, Market, SessionExpired


BIND_HOST = "127.0.0.1"
APP_HOST = "localhost"
DEFAULT_PORT = 5000
MAX_REQUEST_SIZE = 8192
PROJECT_DIR = Path(__file__).resolve().parent
# Today's FYERS login, kept so a restart does not ask for a new one. It is a
# secret: never share this file or commit it.
SESSION_FILE = PROJECT_DIR / "fyers_session.json"


def save_session(client_id: str, token: str) -> None:
    today = str(datetime.now(IST).date())
    data = {"client_id": client_id, "token": token, "day": today}
    try:
        SESSION_FILE.write_text(json.dumps(data), "utf-8")
    except OSError:
        pass  # the login still works; it is just asked again after a restart


def load_session(client_id: str, day: str | None = None) -> str | None:
    """The saved token, if it was made today (IST) for this same client."""
    try:
        saved = json.loads(SESSION_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    today = day or str(datetime.now(IST).date())
    if saved.get("client_id") == client_id and saved.get("day") == today and saved.get("token"):
        return saved["token"]
    return None


def port_from(redirect_uri: str) -> int:
    """The port in a local redirect URI, so FYERS returns to where the app listens."""
    try:
        url = urlparse(redirect_uri)
        port = url.port
    except ValueError:
        return DEFAULT_PORT
    if url.hostname != APP_HOST or port is None or port < 1024:
        return DEFAULT_PORT
    return port


def public_origin_from(redirect_uri: str) -> str | None:
    """The https origin of a tunnel redirect URI such as https://name.devtunnels.ms/, or None."""
    try:
        url = urlparse(redirect_uri)
        url.port  # raises ValueError for a broken port
    except ValueError:
        return None
    if (
        url.scheme != "https"
        or not url.hostname
        or "@" in url.netloc
        or url.path not in ("", "/")
        or url.params
        or url.query
        or url.fragment
    ):
        return None
    return f"https://{url.netloc}"


load_dotenv(PROJECT_DIR / ".env")
REDIRECT_URI = os.getenv("FYERS_REDIRECT_URI", "").strip()
LOGIN_PORT = port_from(REDIRECT_URI)
try:
    PORT = int(os.getenv("FYERS_BIND_PORT", str(LOGIN_PORT)))
except ValueError:
    raise SystemExit("FYERS_BIND_PORT must be a valid TCP port.") from None
if not 1024 <= PORT <= 65535:
    raise SystemExit("FYERS_BIND_PORT must be between 1024 and 65535.")
LOCAL_ORIGIN = f"http://{APP_HOST}:{PORT}"
LOGIN_ORIGIN = f"http://{APP_HOST}:{LOGIN_PORT}"
# A tunnel that forwards to this app. Only the login steps accept its address.
TUNNEL_ORIGIN = public_origin_from(REDIRECT_URI)
LOGIN_URL = f"{TUNNEL_ORIGIN or LOGIN_ORIGIN}/"
LOGIN_HOSTS = {f"{APP_HOST}:{PORT}"} | ({urlparse(TUNNEL_ORIGIN).netloc} if TUNNEL_ORIGIN else set())
LOGIN_ORIGINS = {LOCAL_ORIGIN} | ({TUNNEL_ORIGIN} if TUNNEL_ORIGIN else set())


class FyersLogin:
    def __init__(self) -> None:
        self.client_id = os.getenv("FYERS_APP_ID", "").strip()
        self.secret_key = os.getenv("FYERS_APP_SECRET", "").strip()
        self.redirect_uri = REDIRECT_URI
        self.session = None
        self.state = None
        self.market = None  # set after login; kept in memory only
        self.access_token = None

        if not self.client_id or not self.secret_key or not self.redirect_uri:
            raise SystemExit(
                "Set FYERS_APP_ID, FYERS_APP_SECRET, and FYERS_REDIRECT_URI in .env."
            )
        allowed_redirects = {f"{LOGIN_ORIGIN}/"} | ({f"{TUNNEL_ORIGIN}/"} if TUNNEL_ORIGIN else set())
        if self.redirect_uri not in allowed_redirects:
            raise SystemExit(
                f"Set FYERS_REDIRECT_URI to {LOGIN_ORIGIN}/ or to an https tunnel address "
                "such as https://name.devtunnels.ms/, and register that exact "
                "redirect URI in your FYERS app."
            )
        saved = load_session(self.client_id)
        if saved:
            self.market = Market.connect(self.client_id, saved)
            self.access_token = saved

    def refresh_saved_session(self) -> bool:
        """Connect a service to a new token logged in through the main app."""
        saved = load_session(self.client_id)
        if not saved or saved == self.access_token:
            return False
        self.market = Market.connect(self.client_id, saved)
        self.access_token = saved
        return True

    def start(self) -> str:
        state = secrets.token_urlsafe(24)
        session = fyersModel.SessionModel(
            client_id=self.client_id,
            secret_key=self.secret_key,
            redirect_uri=self.redirect_uri,
            response_type="code",
            state=state,
            grant_type="authorization_code",
        )
        login_url = session.generate_authcode()
        if not isinstance(login_url, str) or not login_url.startswith("https://"):
            raise RuntimeError("FYERS did not return a valid login URL.")

        self.session = session
        self.state = state
        return login_url

    def complete(self, redirected_url: str) -> None:
        if self.session is None or self.state is None:
            raise ValueError("Start a FYERS login before submitting the redirect URL.")

        query = parse_qs(urlparse(redirected_url).query)
        auth_code = query.get("auth_code", [""])[0]
        returned_state = query.get("state", [""])[0]
        if not auth_code:
            raise ValueError("The URL does not contain an auth_code.")
        if returned_state != self.state:
            raise ValueError("The returned state did not match; login was stopped.")

        session = self.session
        self.session = None
        self.state = None
        session.set_token(auth_code)
        response = session.generate_token()
        if (
            not isinstance(response, dict)
            or response.get("s") != "ok"
            or not response.get("access_token")
        ):
            message = (
                response.get("message", "Unexpected response")
                if isinstance(response, dict)
                else "Unexpected response"
            )
            raise ValueError(f"FYERS token generation failed: {message}")
        self.market = Market.connect(self.client_id, response["access_token"])
        self.access_token = response["access_token"]
        save_session(self.client_id, response["access_token"])


class LocalHTTPServer(ThreadingHTTPServer):
    # On Windows, address reuse lets a second copy share the port unnoticed.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int], service: FyersLogin) -> None:
        self.service = service
        super().__init__(address, RequestHandler)

    def handle_error(self, request, client_address) -> None:
        # The browser dropping a request (reload, closed tab) is not a fault.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


class RequestHandler(BaseHTTPRequestHandler):
    server: LocalHTTPServer

    def end_headers(self) -> None:
        # Only this app's own files may run here, and no site may frame it.
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        if path.startswith("/api/"):
            self._get_data(path, parse_qs(url.query))
            return
        files = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/dashboard": ("dashboard.html", "text/html; charset=utf-8"),
            "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
            "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
            "/indicators.js": ("indicators.js", "text/javascript; charset=utf-8"),
            "/icon.svg": ("algo_bot/icon.svg", "image/svg+xml"),
        }
        if path not in files:
            self.send_error(404)
            return

        filename, content_type = files[path]
        content = (PROJECT_DIR / filename).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _get_data(self, path: str, query: dict[str, list[str]]) -> None:
        # The Host check stops other websites reaching this data through DNS tricks.
        if self.headers.get("Host") != f"{APP_HOST}:{PORT}":
            self._send_json(403, {"error": "Request must come from this local app."})
            return
        market = self.server.service.market
        if market is None:
            self._send_json(401, {"error": "Log in to FYERS first."})
            return

        def value(name: str) -> str:
            return query.get(name, [""])[0]

        symbols = [s for s in value("symbols").split(",") if s]
        try:
            if path == "/api/stocks":
                result = market.stocks(value("list"), value("search"))
            elif path == "/api/quotes":
                result = market.quotes(symbols)
            elif path == "/api/history":
                since = int(value("since")) if value("since") else None
                candles = market.candles(value("symbol"), value("timeframe"), since)
                result = {"candles": candles}
            elif path == "/api/scan":
                result = market.scan(symbols)
            else:
                self._send_json(404, {"error": "Unknown local app action."})
                return
        except SessionExpired as error:
            self.server.service.market = None
            self._send_json(401, {"error": str(error)})
            return
        except ValueError as error:
            self._send_json(400, {"error": str(error)})
            return
        except OSError:
            self._send_json(502, {"error": "Could not reach FYERS. Check your internet."})
            return
        except Exception:
            # Keep the details in the terminal and still answer the browser.
            traceback.print_exc()
            self._send_json(500, {"error": "Something went wrong. See the terminal."})
            return
        self._send_json(200, result)

    def do_POST(self) -> None:
        if (
            self.headers.get("Origin") not in LOGIN_ORIGINS
            or self.headers.get("Host") not in LOGIN_HOSTS
        ):
            self._send_json(403, {"error": "Request must come from this local app."})
            return

        if self.headers.get_content_type() != "application/json":
            self._send_json(415, {"error": "Expected a JSON request."})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid request length."})
            return
        if content_length <= 0 or content_length > MAX_REQUEST_SIZE:
            self._send_json(413, {"error": "Invalid request size."})
            return

        try:
            body = json.loads(self.rfile.read(content_length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "Invalid JSON request."})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "Invalid request data."})
            return

        if self.path == "/api/login":
            try:
                login_url = self.server.service.start()
            except RuntimeError as error:
                self._send_json(502, {"error": str(error)})
                return
            self._send_json(200, {"login_url": login_url})
            return

        if self.path == "/api/complete":
            redirected_url = body.get("redirected_url")
            if not isinstance(redirected_url, str):
                self._send_json(400, {"error": "Paste the full redirected URL."})
                return
            try:
                self.server.service.complete(redirected_url.strip())
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
                return
            except OSError:
                self._send_json(502, {"error": "Could not reach FYERS. Try logging in again."})
                return
            self._send_json(200, {"message": "FYERS login successful."})
            return

        self._send_json(404, {"error": "Unknown local app action."})

    def _send_json(self, status: int, data: dict) -> None:
        content = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    """Start the unified login, market and strategy dashboard."""
    from algo_bot.__main__ import main as run_dashboard

    run_dashboard()


if __name__ == "__main__":
    main()
