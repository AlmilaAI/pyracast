import os

REQUIRED_SETTINGS = ("SONAR_TOKEN", "SONAR_PROJECT_KEY", "SONAR_ORGANIZATION")


def main() -> None:
    missing = [name for name in REQUIRED_SETTINGS if not os.environ.get(name)]
    if missing:
        raise SystemExit("Missing Sonar configuration: " + ", ".join(missing))


if __name__ == "__main__":
    main()
