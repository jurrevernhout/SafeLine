from flask import Flask, render_template, request, redirect, url_for, session, jsonify
import csv
import io
import os
from urllib.parse import urlparse
import requests
from requests.auth import HTTPBasicAuth
from dotenv import load_dotenv
from schema import SCHEMA, validate_and_transform
from encrypted_csv import EncryptedCSV

# Load environment variables from .env
load_dotenv()

FUSEKI_BASE = os.getenv("FUSEKI_BASE", "http://localhost:3030")
FUSEKI_ADMIN_USER = os.getenv("FUSEKI_ADMIN_USER")
FUSEKI_ADMIN_PASSWORD = os.getenv("FUSEKI_ADMIN_PASSWORD")

AG_BASE_URL = os.getenv("AG_BASE_URL")
AG_REPO = os.getenv("AG_REPO")
AG_USER = os.getenv("AG_USER")
AG_PASSWORD = os.getenv("AG_PASSWORD")

REPORTER_PASS = os.getenv("REPORTER_PASSWORD")
REVIEWER_PASS = os.getenv("REVIEWER_PASSWORD")

# --- HTTPS / TLS settings -------------------------------------------------
# Certificate + key used when Flask serves TLS itself (python app.py).
TLS_CERT_FILE = os.getenv("TLS_CERT_FILE")
TLS_KEY_FILE = os.getenv("TLS_KEY_FILE")
# Set to 1 when running behind a TLS-terminating reverse proxy (nginx, Render, ...)
# so the X-Forwarded-Proto header is trusted to detect HTTPS.
TRUST_PROXY = os.getenv("TRUST_PROXY", "0") == "1"
# Optional CA bundle for verifying upstream servers (e.g. a self-signed AllegroGraph cert).
# Certificate verification is always on; this only changes which CAs are trusted.
UPSTREAM_CA_BUNDLE = os.getenv("UPSTREAM_CA_BUNDLE") or True

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")

if TRUST_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Session cookie is only ever sent over HTTPS and is not readable from JS
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PREFERRED_URL_SCHEME="https",
)


@app.before_request
def enforce_https():
    """Redirect any plain-HTTP request to HTTPS (308 keeps POST bodies intact)."""
    if not request.is_secure:
        return redirect(request.url.replace("http://", "https://", 1), code=308)


@app.after_request
def set_security_headers(response):
    # Tell browsers to only ever use HTTPS for this site
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# Hosts where plain http:// is allowed: traffic to them never leaves this machine
# (e.g. a local AllegroGraph started with docker compose).
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def require_https(url, service_name):
    """Refuse to talk to an upstream service over anything other than HTTPS.

    Exception: http:// to this machine itself (loopback), for local development.
    """
    parsed = urlparse(url or "")
    if parsed.scheme.lower() == "https":
        return url
    if parsed.scheme.lower() == "http" and parsed.hostname in LOOPBACK_HOSTS:
        return url
    raise ValueError(f"{service_name} URL must use https:// (got: {url!r})")

# Reports are stored encrypted at rest (Fernet). Plaintext only exists in memory.
LEGACY_PLAINTEXT_CSV = "reports.csv"
CSV_FILE = "reports.csv.enc"
CSV_HEADERS = list(SCHEMA.keys())
store = EncryptedCSV(CSV_FILE, CSV_HEADERS, os.getenv("CSV_ENCRYPTION_KEY"))

# One-time migration: encrypt an old plaintext reports.csv, then remove it
if store.migrate_plaintext(LEGACY_PLAINTEXT_CSV):
    print(f"Encrypted {LEGACY_PLAINTEXT_CSV} -> {CSV_FILE} and removed the plaintext file.")

# Create the encrypted CSV with schema-driven headers if it does not exist
store.ensure_exists()

@app.route("/", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        role = request.form.get("role")
        password = request.form.get("password")

        if role == "reporter" and password == REPORTER_PASS:
            session["role"] = role
            return redirect(url_for("form"))
        elif role == "reviewer" and password == REVIEWER_PASS:
            session["role"] = role
            return redirect(url_for("reviewer"))
        else:
            return render_template("login.html", error=True)

    return render_template("login.html")

@app.route("/form")
def form():
    if "role" not in session or session["role"] != "reporter":
        return redirect(url_for("login"))
    return render_template("form.html", role=session["role"])

@app.route("/reviewer")
def reviewer():
    if "role" not in session or session["role"] != "reviewer":
        return redirect(url_for("login"))

    rows = []
    display_headers = CSV_HEADERS  # Fallback

    # Decrypted in memory only
    csv_text = store.read_text()
    if csv_text:
        reader = csv.reader(io.StringIO(csv_text))
        try:
            # 1. Grab the physical headers from the file
            file_headers = next(reader)
            if file_headers:
                display_headers = file_headers

            # 2. Map data specifically to physical headers
            for row_data in reader:
                # Skip completely blank lines
                if any(str(cell).strip() for cell in row_data):
                    # Pad the row data safely in case the row is shorter than headers
                    padded_data = row_data + [""] * (len(display_headers) - len(row_data))
                    row_dict = dict(zip(display_headers, padded_data))
                    rows.append(row_dict)
        except StopIteration:
            pass

    # Pass the physical headers extracted directly from the file
    return render_template("reviewer.html", role=session["role"], headers=display_headers, rows=rows)

@app.route("/submit", methods=["POST"])
def submit():
    if "role" not in session or session["role"] != "reporter":
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    # Schema-driven validation and transformation
    validated, errors = validate_and_transform(request.form)

    if errors:
        return jsonify({"success": False, "message": "Validation failed", "errors": errors}), 400

    # Guarantee column order mapped by SCHEMA keys
    row = [validated.get(field, "") for field in CSV_HEADERS]

    # Decrypt, append, re-encrypt (headers are re-added if the file was emptied)
    store.append_row(row)

    return jsonify({"success": True, "message": "Report submitted successfully."})

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

def ensure_fuseki_dataset(dataset_name):
    url = f"{FUSEKI_BASE}/$/datasets"
    auth = HTTPBasicAuth(FUSEKI_ADMIN_USER, FUSEKI_ADMIN_PASSWORD)
    resp = requests.get(url, auth=auth, timeout=10)
    if resp.status_code == 200:
        datasets = resp.json().get("datasets", [])
        for ds in datasets:
            if ds.get("ds.name") == f"/{dataset_name}":
                return True
    
    create_url = f"{FUSEKI_BASE}/$/datasets"
    data = {"dbName": dataset_name, "dbType": "tdb2"}
    requests.post(create_url, data=data, auth=auth, timeout=10)
    return True

@app.route("/convert_and_upload", methods=["POST"])
def convert_and_upload():
    if "role" not in session:
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    try:
        from csv_reports_to_rdf import convert_text
        ttl_data = convert_text(store.read_text())
    except Exception as e:
        return jsonify({"success": False, "message": f"Conversion failed: {e}"}), 500

    try:
        ensure_fuseki_dataset("sord")
    except requests.exceptions.RequestException as e:
        return jsonify({"success": False, "message": f"Could not ensure Fuseki dataset: {e}"}), 502

    data_url = f"{FUSEKI_BASE}/sord/data"
    try:
        headers = {"Content-Type": "text/turtle"}
        auth = HTTPBasicAuth(FUSEKI_ADMIN_USER, FUSEKI_ADMIN_PASSWORD)
        resp = requests.put(data_url, data=ttl_data, headers=headers, auth=auth, timeout=20)

        if resp.status_code not in (200, 201, 204):
            return jsonify({
                "success": False,
                "message": f"Fuseki upload failed (HTTP {resp.status_code}): {resp.text[:200]}"
            }), 502

    except requests.exceptions.RequestException as e:
        return jsonify({
            "success": False,
            "message": f"Could not reach Fuseki at {data_url}: {e}"
        }), 502

    return jsonify({"success": True, "message": "Data converted and uploaded to Fuseki successfully."})

@app.route("/convert_and_upload_allegrograph", methods=["POST"])
def convert_and_upload_allegrograph():
    if "role" not in session:
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    try:
        from csv_reports_to_rdf import convert_text
        ttl_data = convert_text(store.read_text())
    except Exception as e:
        return jsonify({"success": False, "message": f"Conversion failed: {e}"}), 500

    if not all([AG_BASE_URL, AG_REPO, AG_USER, AG_PASSWORD]):
        return jsonify({"success": False, "message": "AllegroGraph credentials not fully configured in environment."}), 500

    # Clean up the base URL in case '/webview' was accidentally included in the .env
    base_url = AG_BASE_URL.replace("/webview", "").rstrip("/")
    try:
        require_https(base_url, "AllegroGraph")
    except ValueError as e:
        return jsonify({"success": False, "message": str(e)}), 500
    data_url = f"{base_url}/repositories/{AG_REPO}/statements"

    try:
        headers = {"Content-Type": "text/turtle"}
        auth = HTTPBasicAuth(AG_USER, AG_PASSWORD)
        
        # PUT to /statements replaces ALL statements in the repository (POST would
        # only append). The full de-identified dataset is sent each time, so an
        # updated report replaces its old version instead of piling up next to it
        # (R3.9), and data from older uploads is cleared.
        # verify: TLS certificate is always checked. allow_redirects=False so a
        # redirect can never silently downgrade the upload (and credentials) to HTTP.
        resp = requests.put(
            data_url, data=ttl_data, headers=headers, auth=auth, timeout=20,
            verify=UPSTREAM_CA_BUNDLE, allow_redirects=False,
        )

        if resp.status_code not in (200, 201, 204):
            return jsonify({
                "success": False,
                "message": f"AllegroGraph upload failed (HTTP {resp.status_code}): {resp.text[:200]}"
            }), 502

    except requests.exceptions.RequestException as e:
        return jsonify({
            "success": False,
            "message": f"Could not reach AllegroGraph at {data_url}: {e}"
        }), 502

    return jsonify({"success": True, "message": "Data converted and uploaded to AllegroGraph successfully."})

if __name__ == "__main__":
    if TLS_CERT_FILE and TLS_KEY_FILE:
        ssl_context = (TLS_CERT_FILE, TLS_KEY_FILE)
    else:
        # Local development only: throwaway self-signed cert (needs the 'cryptography' package).
        print("WARNING: TLS_CERT_FILE/TLS_KEY_FILE not set, using a temporary self-signed certificate.")
        ssl_context = "adhoc"
    app.run(debug=False, ssl_context=ssl_context)