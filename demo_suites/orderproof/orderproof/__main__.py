import argparse
from pathlib import Path

from . import create_app


def main():
    parser = argparse.ArgumentParser(description="拾页纸品 · 本地模拟收银台")
    parser.add_argument("--port", type=int, default=18731)
    parser.add_argument("--db", type=Path, default=Path("instance/shop.sqlite"))
    args = parser.parse_args()
    app = create_app(args.db)
    with app.extensions["jobs"].running():
        app.run(host="127.0.0.1", port=args.port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
