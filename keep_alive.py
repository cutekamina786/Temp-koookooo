import logging
import threading

from flask import Flask

log = logging.getLogger("keep_alive")

flask_app = Flask(__name__)


@flask_app.route("/")
def home():
    return "KuKuFM Telegram Bot is alive and running✅🚀.", 200


@flask_app.route("/health")
def health():
    return {"status": "ok"}, 200


def _run(port: int):
    # use_reloader=False is required — Flask's reloader spawns a second
    # process, which would also try to start the Telegram bot.
    flask_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def keep_alive(port: int = 8080):
    """Start the Flask server in a background daemon thread."""
    t = threading.Thread(target=_run, args=(port,), daemon=True)
    t.start()
    log.info(f"🌐 Flask keep-alive server started on port {port}")
