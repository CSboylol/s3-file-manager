import os
import re
import socket
from datetime import datetime, timezone

from flask import Flask, request, redirect, url_for, render_template, flash, send_file
import boto3
from botocore.exceptions import ClientError

# -------------------------
# Config
# -------------------------
BUCKET = os.environ.get("BUCKET", "newbucket-horizon-s3")
PORT = int(os.environ.get("PORT", "8001"))
REGION = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "eu-central-1"
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "50"))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

s3 = boto3.client("s3", region_name=REGION)

# -------------------------
# Helpers
# -------------------------
SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9._/\- ]+")

def sanitize_key(filename: str) -> str:
    # Keep it simple: allow letters, numbers, dot, underscore, dash, slash, space
    name = filename.strip().replace("\\", "/")
    name = SAFE_KEY_RE.sub("_", name)
    name = name.replace("..", "_")
    name = name.lstrip("/")
    if not name:
        name = f"file_{int(datetime.now().timestamp())}"
    return name

def list_objects(prefix: str = ""):
    items = []
    token = None
    while True:
        kwargs = {"Bucket": BUCKET, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token

        resp = s3.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            key = obj["Key"]
            size = obj.get("Size", 0)
            lm = obj.get("LastModified")
            if lm and hasattr(lm, "astimezone"):
                lm = lm.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            else:
                lm = ""
            items.append({"key": key, "size": size, "last_modified": lm})

        if resp.get("IsTruncated"):
            token = resp.get("NextContinuationToken")
        else:
            break

    # newest first (best-effort)
    items.sort(key=lambda x: x["last_modified"], reverse=True)
    return items

def presign_download_url(key: str, expires: int = 300):
    return s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": BUCKET, "Key": key},
        ExpiresIn=expires
    )

# -------------------------
# Routes
# -------------------------
@app.get("/health")
def health():
    # Minimal but real: can we talk to S3 and list bucket (HEAD)
    try:
        s3.head_bucket(Bucket=BUCKET)
        return "OK", 200
    except ClientError as e:
        return f"S3 ERROR: {e.response.get('Error', {}).get('Code', 'Unknown')}", 500

@app.get("/")
def index():
    prefix = request.args.get("prefix", "").strip()
    try:
        items = list_objects(prefix=prefix)
    except ClientError as e:
        flash(f"S3 list error: {e}", "error")
        items = []
    return render_template(
        "index.html",
        bucket=BUCKET,
        region=REGION,
        hostname=socket.gethostname(),
        prefix=prefix,
        items=items,
        max_upload_mb=MAX_UPLOAD_MB,
    )

@app.post("/upload")
def upload():
    prefix = request.form.get("prefix", "").strip()
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Please choose a file to upload.", "error")
        return redirect(url_for("index", prefix=prefix))

    # Size guard (best-effort, relies on client + server settings)
    f.stream.seek(0, os.SEEK_END)
    size = f.stream.tell()
    f.stream.seek(0)
    if size > MAX_UPLOAD_MB * 1024 * 1024:
        flash(f"File too large. Max is {MAX_UPLOAD_MB} MB.", "error")
        return redirect(url_for("index", prefix=prefix))

    filename = sanitize_key(f.filename)
    key = f"{prefix.rstrip('/')}/{filename}".lstrip("/") if prefix else filename

    try:
        s3.upload_fileobj(f, BUCKET, key)
        flash(f"Uploaded: {key}", "success")
    except ClientError as e:
        flash(f"S3 upload error: {e}", "error")

    return redirect(url_for("index", prefix=prefix))

@app.post("/delete")
def delete():
    prefix = request.form.get("prefix", "").strip()
    key = request.form.get("key", "").strip()
    if not key:
        flash("Missing key.", "error")
        return redirect(url_for("index", prefix=prefix))

    try:
        s3.delete_object(Bucket=BUCKET, Key=key)
        flash(f"Deleted: {key}", "success")
    except ClientError as e:
        flash(f"S3 delete error: {e}", "error")

    return redirect(url_for("index", prefix=prefix))

@app.get("/download")
def download():
    key = request.args.get("key", "").strip()
    if not key:
        return "Missing key", 400

    try:
        url = presign_download_url(key, expires=300)
        return redirect(url)
    except ClientError as e:
        return f"S3 presign error: {e}", 500

@app.get("/raw")
def raw():
    # Optional: stream through the server (not presigned). Useful for demos.
    key = request.args.get("key", "").strip()
    if not key:
        return "Missing key", 400
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=key)
        body = obj["Body"]
        # Flask can send file-like objects, but Body is a streaming object.
        # We'll save to /tmp for simplicity.
        tmp_path = f"/tmp/{os.path.basename(key) or 'file'}"
        with open(tmp_path, "wb") as out:
            out.write(body.read())
        return send_file(tmp_path, as_attachment=True, download_name=os.path.basename(key))
    except ClientError as e:
        return f"S3 get error: {e}", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=False)
