import hashlib
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
import requests
import urllib3
from botocore import UNSIGNED
from botocore.config import Config
from tuya_connector import TuyaOpenAPI

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- TUYA PLUG SETTINGS (Secrets kept hardcoded; a Render env var of the same name overrides) ---
TUYA_ACCESS_ID = os.environ.get("TUYA_ACCESS_ID") or "ewtcedjchygrv47mpx9v"
TUYA_ACCESS_SECRET = os.environ.get("TUYA_ACCESS_SECRET") or "fe5d5d91ccd741f5b1b8b0063b7b4abd"
TUYA_DEVICE_ID = os.environ.get("TUYA_DEVICE_ID") or "ebb1453d5297cf2ec9naor"  # 'freg' = Grid Sensor
TUYA_ENDPOINT = "https://openapi.tuyaus.com"       # Western America Data Center

# --- TCL AC SETTINGS ---
TCL_EMAIL = os.environ.get("TCL_EMAIL")
TCL_PASSWORD = os.environ.get("TCL_PASSWORD")
AC1 = "C-0JABFAAAI"
LOAD_BALANCE_URL = "https://eu-api-prod.aws.tcljd.com/v1/auth/service/loadBalance"
APP_ID = "wx6e1af3fa84fbe523"
AWS_REGION = "eu-central-1"
IOT_ENDPOINT = "https://data.iot.eu-central-1.amazonaws.com"

# TLS is verified for the TCL login/token hosts and Cognito, where the password hash and tokens
# travel. Set TCL_TLS_VERIFY=0 on Render only if one of those hosts starts failing certificate checks.
TCL_TLS_VERIFY = os.environ.get("TCL_TLS_VERIFY", "1") != "0"
# The legacy data.iot.<region> endpoint serves a certificate chain that current CA bundles reject,
# so verification has to stay off for this one client.
IOT_TLS_VERIFY = False

# --- TIMING ---
POLL_INTERVAL_S = 120          # Never below 110: two Tuya calls per loop must stay under 53,908/month
HTTP_TIMEOUT = (10, 20)        # (connect, read) seconds, applied to every outbound HTTP request
OUTAGE_CONFIRM_DELAY_S = 10    # Pause before re-checking an outage that rests on a single failed ping
VERIFY_WINDOW_S = 900          # Fast reinforcement window after the first command of a transition
RESEND_INTERVAL_S = 240        # Blind resend spacing inside the window while the AC stays silent
SLOW_RESEND_INTERVAL_S = 900   # Blind resend spacing after the window (grid OFF only)
CLOCK_SKEW_S = 5               # Tolerance between this host's clock and AWS shadow timestamps
CREDS_MAX_AGE_S = 3000         # Refresh AWS credentials after 50 minutes at the latest
LOGIN_BACKOFF_MAX_S = 1800
STALL_LIMIT_S = 1200           # Exit (Render restarts the service) if the loop stops ticking this long

AWS_CLIENT_OPTIONS = {
    "connect_timeout": 10,
    "read_timeout": 20,
    "retries": {"max_attempts": 2, "mode": "standard"},
}

GRID_ON_STATE = {
    "powerSwitch": 1,
    "power": "on",
    "workMode": 4,             # 0=Auto, 1=Cool, 2=Dry, 3=Fan, 4=Heat
    "targetTemperature": 30,
    "verticalDirection": 1,    # 1 = Up-Down swing ON
    "horizontalDirection": 1,  # 1 = Left-Right swing ON
    "generatorMode": 0,
    "turbo": 1,
}
# TCL firmware ignores "power" unless powerSwitch is sent as an integer.
GRID_OFF_STATE = {
    "powerSwitch": 0,
    "power": "off",
}

# Passive GET /devices/{id} stays cached as online for hours after a sudden power loss, so every
# online reading is confirmed by delivering a real command to the plug.
PLUG_PING = {"commands": [{"code": "switch_1", "value": True}]}

# Failures of the Tuya API call itself (auth, signature, clock, rate limit, quota). They say nothing
# about whether the plug has power, so they must never be read as a grid outage. Every other failed
# ping still counts as "plug unreachable".
TUYA_API_ERROR_CODES = {1004, 1010, 1011, 1012, 1013, 1110, 28841002, 28841004}
TUYA_API_ERROR_HINTS = ("token", "sign invalid", "request time", "quota", "subscription", "frequent", "over limit")


class Heartbeat:
    def __init__(self):
        self.last_tick = time.monotonic()

    def tick(self):
        self.last_tick = time.monotonic()

    def age(self):
        return time.monotonic() - self.last_tick


HEARTBEAT = Heartbeat()


class RenderHealthCheckServer(BaseHTTPRequestHandler):
    def _respond(self, with_body):
        body = json.dumps({"status": "ok", "last_loop_age_s": int(HEARTBEAT.age())}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self): self._respond(True)
    def do_HEAD(self): self._respond(False)
    def log_message(self, format, *args): return


def run_health_check_server():
    port = int(os.environ.get("PORT", 10000))
    ThreadingHTTPServer(("0.0.0.0", port), RenderHealthCheckServer).serve_forever()


def run_watchdog():
    # The health endpoint answers from its own thread, so a hung main loop would otherwise look healthy forever.
    while True:
        time.sleep(30)
        if HEARTBEAT.age() > STALL_LIMIT_S:
            logging.critical(f"Main loop stalled for {int(HEARTBEAT.age())}s — exiting so Render restarts the service.")
            os._exit(1)


class TimeoutSession(requests.Session):
    """Applies HTTP_TIMEOUT to requests that set none (tuya_connector never sets one)."""

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        return super().request(method, url, **kwargs)


class TCLRejected(RuntimeError):
    """TCL answered, but refused the login or token exchange."""


def _tcl_json(method, url, **kwargs):
    resp = requests.request(method, url, timeout=HTTP_TIMEOUT, verify=TCL_TLS_VERIFY, **kwargs)
    try:
        return resp.json()
    except ValueError:
        raise RuntimeError(f"TCL returned a non-JSON response (HTTP {resp.status_code}) from {url}")


def _loggable(resp):
    """Top-level scalar fields of a TCL response, with tokens and nested account data removed."""
    if not isinstance(resp, dict):
        return type(resp).__name__
    return {k: v for k, v in resp.items() if "token" not in k.lower() and not isinstance(v, (dict, list))}


def fetch_tcl_tokens(email, password):
    pw_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
    headers = {
        "th_platform": "android",
        "th_version": "4.8.1",
        "th_appbulid": "830",
        "user-agent": "Android",
        "content-type": "application/json; charset=UTF-8",
    }

    login_payload = {
        "equipment": 2, "password": pw_md5, "osType": 1, "username": email,
        "clientVersion": "4.8.1", "osVersion": "6.0", "deviceModel": "Android",
        "captchaRule": 2, "channel": "app"
    }
    login_resp = _tcl_json("POST", "https://pa.account.tcl.com/account/login?clientId=54148614", json=login_payload, headers=headers)
    if login_resp.get("status") != 1:
        raise TCLRejected(f"TCL Login Failed: {_loggable(login_resp)}")

    sso_token = login_resp.get("token")
    # cloud_url_get and refresh_tokens only accept the numeric account ID, never the email.
    user_id = (login_resp.get("user") or {}).get("username")
    if not sso_token or not user_id:
        raise TCLRejected(f"TCL login response is missing the token or numeric user_id: {_loggable(login_resp)}")

    urls_payload = {"ssoId": user_id, "ssoToken": sso_token}
    urls_resp = _tcl_json("POST", "https://prod-center.aws.tcljd.com/v3/global/cloud_url_get", json=urls_payload, headers=headers)
    cloud_url = (urls_resp.get("data") or {}).get("cloud_url")
    if not cloud_url:
        raise TCLRejected(f"Failed to fetch cloud_url: {_loggable(urls_resp)}")

    ref_payload = {"userId": user_id, "ssoToken": sso_token, "appId": APP_ID}
    ref_resp = _tcl_json("POST", f"{cloud_url}/v3/auth/refresh_tokens", json=ref_payload, headers=headers)
    saas_token = (ref_resp.get("data") or {}).get("saasToken")
    if not saas_token:
        raise TCLRejected(f"Failed to fetch saasToken: {_loggable(ref_resp)}")

    return sso_token, saas_token


def _latest_timestamp(meta):
    if isinstance(meta, dict):
        ts = meta.get("timestamp")
        if isinstance(ts, (int, float)):
            return ts
        return max((_latest_timestamp(v) for v in meta.values()), default=0)
    if isinstance(meta, list):
        return max((_latest_timestamp(v) for v in meta), default=0)
    return 0


class TCLCloud:
    def __init__(self):
        self.iot = None
        self.creds_refresh_at = 0
        self.sso_token = None
        self.at_token = None
        self.login_rejections = 0
        self.next_login_at = 0

    def ensure_connected(self):
        if not self.iot or time.time() >= self.creds_refresh_at:
            self.connect()

    def _login(self):
        # Repeated rejected logins are what trips TCL's captcha lock, so they back off exponentially.
        wait = self.next_login_at - time.time()
        if wait > 0:
            raise RuntimeError(f"TCL login is backing off for another {int(wait)}s after {self.login_rejections} rejected attempt(s).")
        try:
            self.sso_token, self.at_token = fetch_tcl_tokens(TCL_EMAIL, TCL_PASSWORD)
        except TCLRejected:
            self.login_rejections += 1
            delay = min(LOGIN_BACKOFF_MAX_S, POLL_INTERVAL_S * 2 ** (self.login_rejections - 1))
            self.next_login_at = time.time() + delay
            raise
        self.login_rejections = 0
        self.next_login_at = 0

    def _load_balance(self):
        headers = {"appid": APP_ID, "ssotoken": self.sso_token, "accesstoken": self.at_token}
        resp = _tcl_json("GET", LOAD_BALANCE_URL, headers=headers)
        data = resp.get("data") or {}
        if data.get("cognitoId") and data.get("cognitoToken"):
            return data
        logging.warning(f"TCL loadBalance returned no Cognito identity: {_loggable(resp)}")
        return None

    def connect(self):
        logging.info("Connecting to TCL AWS IoT...")
        if not TCL_EMAIL or not TCL_PASSWORD:
            raise RuntimeError("Missing TCL_EMAIL or TCL_PASSWORD in Render Environment Variables.")

        if not self.sso_token or not self.at_token:
            self._login()

        data = self._load_balance()
        if data is None:
            logging.warning("TCL tokens expired during load balancing. Re-authenticating...")
            self.sso_token = self.at_token = None
            self._login()
            data = self._load_balance()
            if data is None:
                raise RuntimeError("TCL loadBalance rejected freshly issued tokens.")

        cognito = boto3.client(
            'cognito-identity', region_name=AWS_REGION, verify=None if TCL_TLS_VERIFY else False,
            config=Config(signature_version=UNSIGNED, **AWS_CLIENT_OPTIONS)
        )
        creds = cognito.get_credentials_for_identity(
            IdentityId=data["cognitoId"],
            Logins={'cognito-identity.amazonaws.com': data["cognitoToken"]}
        )['Credentials']

        self.iot = boto3.client(
            'iot-data', region_name=AWS_REGION,
            endpoint_url=IOT_ENDPOINT, verify=IOT_TLS_VERIFY,
            config=Config(**AWS_CLIENT_OPTIONS),
            aws_access_key_id=creds['AccessKeyId'],
            aws_secret_access_key=creds['SecretKey'],
            aws_session_token=creds['SessionToken']
        )
        now = time.time()
        expiration = creds.get("Expiration")
        lifetime = expiration.timestamp() - now if expiration else 3600
        self.creds_refresh_at = now + min(CREDS_MAX_AGE_S, max(60, lifetime - 600))

    def _call_iot(self, call):
        self.ensure_connected()
        try:
            return call(self.iot)
        except Exception as e:
            logging.warning(f"AWS IoT call failed ({e}). Refreshing credentials and retrying once...")
            self.iot = None
            self.connect()
            return call(self.iot)

    def get_ac_state(self):
        """Fetches the AC's live reported state and last check-in timestamp from AWS IoT Shadow."""
        try:
            resp = self._call_iot(lambda iot: iot.get_thing_shadow(thingName=AC1))
            shadow = json.loads(resp['payload'].read().decode('utf-8'))

            reported = shadow.get("state", {}).get("reported", {})
            last_reported_ts = _latest_timestamp(shadow.get("metadata", {}).get("reported", {}))

            power = reported.get("powerSwitch")
            mode = reported.get("workMode")
            temp = reported.get("targetTemperature")
            age = int(time.time() - last_reported_ts) if last_reported_ts else -1
            logging.info(f"AC SHADOW STATE -> powerSwitch: {power} | workMode: {mode} | targetTemp: {temp}°C | Last Report: {age}s ago")

            return {
                "reported": reported,
                "last_reported_ts": last_reported_ts
            }
        except Exception as e:
            logging.error(f"Failed to read AC shadow state: {e}")
            self.iot = None
            return None

    def set_mode(self, is_grid_on):
        desired_state = GRID_ON_STATE if is_grid_on else GRID_OFF_STATE
        payload = json.dumps({"state": {"desired": desired_state}}).encode('utf-8')
        self._call_iot(lambda iot: iot.publish(topic=f"$aws/things/{AC1}/shadow/update", qos=1, payload=payload))


def is_ac_in_target_state(reported, is_grid_on):
    """Checks if the AC's reported shadow already matches the target state."""
    if not reported:
        return False
    if is_grid_on:
        return (
            reported.get("powerSwitch") == 1 and
            reported.get("workMode") == 4 and
            reported.get("targetTemperature") == 30 and
            # An AC left in a generator current-limit mode must be released once the grid is back.
            reported.get("generatorMode", 0) == 0
        )
    else:
        return reported.get("powerSwitch") == 0


def _is_tuya_api_failure(response):
    msg = str(response.get("msg", "")).lower()
    return response.get("code") in TUYA_API_ERROR_CODES or any(hint in msg for hint in TUYA_API_ERROR_HINTS)


def probe_plug(openapi):
    """Returns (is_online, inferred_from_ping). is_online is None when Tuya gave no trustworthy answer."""
    try:
        if not openapi.is_connect():
            openapi.connect()

        response = openapi.get(f"/v1.0/devices/{TUYA_DEVICE_ID}")
        if not response or not response.get("success"):
            logging.error(f"Tuya API Error (Sensor): {response.get('msg') if response else 'no response'}")
            return None, False

        result = response["result"]
        is_online = result.get("online", False)
        inferred_from_ping = False

        # Active Cache-Buster
        if is_online:
            ping_resp = openapi.post(f'/v1.0/devices/{TUYA_DEVICE_ID}/commands', PLUG_PING)

            if not ping_resp or not ping_resp.get("success"):
                err_msg = ping_resp.get("msg", "Unknown error") if ping_resp else "no response"
                if not ping_resp or _is_tuya_api_failure(ping_resp):
                    logging.warning(f"Cache-Buster: Ping rejected by the Tuya API itself ({err_msg}) — not treating it as an outage.")
                    return None, False
                is_online = False
                inferred_from_ping = True
                logging.info(f"Cache-Buster: Plug ping failed ({err_msg}). Assuming physically OFFLINE.")

        logging.info(f"RAW TUYA DATA -> Name: '{result.get('name')}' | Online Status: {is_online}")
        return is_online, inferred_from_ping
    except Exception as e:
        logging.error(f"Failed to fetch Tuya sensor status: {e}")
        return None, False


def get_plug_status(openapi, last_known_state):
    is_online, inferred_from_ping = probe_plug(openapi)

    # One failed ping would otherwise shut the AC down, so a new outage that rests only on that
    # evidence is re-checked once. This costs two extra Tuya calls per outage, not per loop.
    if is_online is False and inferred_from_ping and last_known_state is not False:
        logging.info(f"Outage inferred from a single failed ping — re-checking in {OUTAGE_CONFIRM_DELAY_S}s before acting.")
        time.sleep(OUTAGE_CONFIRM_DELAY_S)
        is_online, _ = probe_plug(openapi)
        if is_online is not False:
            logging.warning("Outage was not confirmed on re-check — ignoring the failed ping.")

    return is_online


def _describe(is_grid_on):
    return "ON (Heat 30°C)" if is_grid_on else "OFF"


class ACController:
    """Drives the AC toward the state required by the last confirmed grid reading."""

    def __init__(self, tcl_cloud):
        self.tcl_cloud = tcl_cloud
        self.target = None
        self.pending = False
        self.first_command_time = 0
        self.last_command_time = 0

    def set_target(self, is_grid_on):
        if is_grid_on == self.target:
            if not self.pending:
                logging.info("Power state unchanged and verified. Skipping commands.")
            return
        self.target = is_grid_on
        self.pending = True
        self.first_command_time = 0
        self.last_command_time = 0

    def _send(self):
        # If this raises, the transition stays pending and is retried on the next cycle.
        self.tcl_cloud.set_mode(self.target)
        now = time.time()
        self.last_command_time = now
        self.first_command_time = self.first_command_time or now

    def reconcile(self):
        if self.target is None:
            return

        # Always inspect current AC shadow state before deciding to send commands
        ac_state = self.tcl_cloud.get_ac_state()

        if not self.pending:
            return

        if ac_state and is_ac_in_target_state(ac_state["reported"], self.target):
            if self.first_command_time:
                logging.info(f"Verified: AC confirmed {_describe(self.target)} in shadow — reinforcement complete.")
            else:
                logging.info("AC is already in the desired state — skipping redundant command.")
            self.pending = False
            return

        if not self.first_command_time:
            if self.target:
                logging.info("Grid is ON -> Sending command: AC ON (Heat 30°C, Swing ON, Grid Mode, Turbo)")
            else:
                logging.info("Grid is OFF -> Sending command: AC OFF")
            self._send()
            return

        now = time.time()
        in_window = now - self.first_command_time <= VERIFY_WINDOW_S

        # Grid ON gives up after the window so it never fights a manual change indefinitely. Grid OFF
        # keeps going: an AC that boots late on generator power must still be shut down.
        if self.target and not in_window:
            logging.warning("15-minute verification window expired — stopping reinforcement checks.")
            self.pending = False
            return

        since_command = now - self.last_command_time
        ac_reported_since_command = bool(ac_state) and ac_state["last_reported_ts"] >= self.last_command_time - CLOCK_SKEW_S

        if ac_reported_since_command:
            due = in_window or since_command >= RESEND_INTERVAL_S
            reason = "AC online with mismatched state"
        else:
            due = since_command >= (RESEND_INTERVAL_S if in_window else SLOW_RESEND_INTERVAL_S)
            reason = "periodic fallback"

        if due:
            logging.info(f"Reinforcement ({reason}): Resending '{_describe(self.target)}' command.")
            self._send()
        elif ac_state is None:
            logging.warning("Could not read AC shadow this cycle — will retry verification next cycle.")
        else:
            logging.info("AC has not reported since the last command (offline/booting) — holding reinforcement until it checks in or the fallback timer fires.")


def main():
    if not TCL_EMAIL or not TCL_PASSWORD:
        raise SystemExit("Missing TCL_EMAIL or TCL_PASSWORD in Render Environment Variables.")

    threading.Thread(target=run_health_check_server, daemon=True).start()
    threading.Thread(target=run_watchdog, daemon=True).start()

    tcl_cloud = TCLCloud()
    tuya_api = TuyaOpenAPI(TUYA_ENDPOINT, TUYA_ACCESS_ID, TUYA_ACCESS_SECRET)
    tuya_api.session = TimeoutSession()
    controller = ACController(tcl_cloud)
    uncertain_since = None

    while True:
        HEARTBEAT.tick()
        try:
            is_grid_online = get_plug_status(tuya_api, controller.target)

            if is_grid_online is None:
                uncertain_since = uncertain_since or time.time()
                logging.warning(f"Grid status uncertain for {int(time.time() - uncertain_since)}s — holding current state.")
            else:
                uncertain_since = None
                controller.set_target(is_grid_online)

            # Runs even while the grid reading is uncertain, so a pending command keeps being verified.
            controller.reconcile()

        except Exception as e:
            logging.error(f"Loop error: {e}")

        HEARTBEAT.tick()
        time.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    main()
