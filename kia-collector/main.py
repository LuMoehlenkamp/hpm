"""Read vehicle state of charge from Hyundai/Kia Connect."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import time
from pathlib import Path

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from hyundai_kia_connect_api.VehicleManager import VehicleManager
from hyundai_kia_connect_api.const import (
	BRAND_GENESIS,
	BRAND_HYUNDAI,
	BRAND_KIA,
	REGION_AUSTRALIA,
	REGION_BRAZIL,
	REGION_CANADA,
	REGION_CHINA,
	REGION_EUROPE,
	REGION_INDIA,
	REGION_NZ,
	REGION_USA,
)

logging.basicConfig(
	level=logging.INFO,
	format="%(asctime)s  %(levelname)-8s  %(message)s",
)
logger = logging.getLogger(__name__)


BRAND_MAP = {
	BRAND_GENESIS.lower(): 3,
	BRAND_HYUNDAI.lower(): 2,
	BRAND_KIA.lower(): 1,
}

REGION_MAP = {
	REGION_AUSTRALIA.lower(): 5,
	REGION_BRAZIL.lower(): 8,
	REGION_CANADA.lower(): 2,
	REGION_CHINA.lower(): 4,
	REGION_EUROPE.lower(): 1,
	REGION_INDIA.lower(): 6,
	REGION_NZ.lower(): 7,
	"nz": 7,
	REGION_USA.lower(): 3,
	"us": 3,
}


def load_env_file(env_path: Path) -> None:
	if not env_path.exists():
		return

	for raw_line in env_path.read_text(encoding="utf-8").splitlines():
		line = raw_line.strip()
		if not line or line.startswith("#"):
			continue
		if line.startswith("export "):
			line = line[len("export ") :].strip()
		if "=" not in line:
			continue

		key, value = line.split("=", 1)
		key = key.strip()
		value = value.strip()

		if value and value[0] == value[-1] and value[0] in {'"', "'"}:
			value = value[1:-1]

		os.environ.setdefault(key, value)


def read_required_env(name: str) -> str:
	value = os.getenv(name)
	if not value:
		raise SystemExit(f"Missing required environment variable: {name}")
	return value


def parse_brand(value: str) -> int:
	normalized = value.strip().lower()
	if normalized in BRAND_MAP:
		return BRAND_MAP[normalized]
	raise SystemExit("Unsupported brand. Use Genesis, Hyundai, or Kia.")


def parse_region(value: str) -> int:
	normalized = value.strip().lower()
	if normalized in REGION_MAP:
		return REGION_MAP[normalized]
	raise SystemExit(
		"Unsupported region. Use Australia, Brazil, Canada, China, Europe, India, New Zealand, or USA."
	)


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description="Read vehicle SOC from Hyundai/Kia Connect using an env file."
	)
	parser.add_argument(
		"--env-file",
		default=".env",
		help="Path to the env file with login details (default: .env)",
	)
	parser.add_argument(
		"--force-refresh",
		action="store_true",
		help="Force a fresh vehicle state fetch instead of using the cached state.",
	)
	return parser


def get_soc(vehicle) -> int | None:
	if vehicle.ev_battery_percentage is not None:
		return vehicle.ev_battery_percentage
	return vehicle.car_battery_percentage


def get_soh(vehicle) -> int | None:
	return vehicle.ev_battery_soh_percentage


def get_car_battery_percentage(vehicle) -> int | None:
	return vehicle.car_battery_percentage


def get_last_updated_at(vehicle):
	return vehicle._last_updated_at


def fetch_vehicle_data(env_file: str, force_refresh: bool = False) -> None:
	"""Query vehicle data from Hyundai/Kia Connect and log the results."""
	load_env_file(Path(env_file).expanduser())

	region = parse_region(os.getenv("HK_REGION", REGION_EUROPE))
	brand = parse_brand(os.getenv("HK_BRAND", BRAND_KIA))
	language = os.getenv("HK_LANGUAGE", "en")
	username = read_required_env("HK_USERNAME")
	password = read_required_env("HK_PASSWORD")
	pin = os.getenv("HK_PIN")

	manager = VehicleManager(
		region=region,
		brand=brand,
		username=username,
		password=password,
		pin=pin,
		language=language,
	)

	login_result = manager.login()
	if login_result is not True:
		logger.error(
			"Login requires OTP. This script currently supports username/password/pin login only."
		)
		return

	if force_refresh:
		manager.force_refresh_all_vehicles_states()
	else:
		manager.update_all_vehicles_with_cached_state()

	if not manager.vehicles:
		logger.error("No vehicles found for the configured account.")
		return

	for vehicle in sorted(
		manager.vehicles.values(), key=lambda item: (item.name or "", item.id or "")
	):
		label = vehicle.name or vehicle.id or "unknown vehicle"
		soc = get_soc(vehicle)
		soh = get_soh(vehicle)
		soc_str = f"{soc}%" if soc is not None else "unavailable"
		soh_str = f"{soh}%" if soh is not None else "unavailable"
		battery = get_car_battery_percentage(vehicle)
		last_updated_at = get_last_updated_at(vehicle)
		battery_str = f"{battery}%" if battery is not None else "unavailable"
		last_updated_str = last_updated_at.isoformat() if last_updated_at is not None else "unavailable"
		logger.info("%s: SOC=%s  SOH=%s  battery=%s  last_updated_at=%s", label, soc_str, soh_str, battery_str, last_updated_str)
		# print(vehicle)


def main() -> int:
	parser = build_parser()
	args = parser.parse_args()

	load_env_file(Path(args.env_file).expanduser())

	interval_minutes = int(os.getenv("HK_POLL_INTERVAL", "15"))
	db_path = os.getenv("HK_JOBSTORE_DB", "jobs.sqlite")

	jobstores = {
		"default": SQLAlchemyJobStore(url=f"sqlite:///{db_path}"),
	}
	scheduler = BackgroundScheduler(jobstores=jobstores)
	scheduler.add_job(
		fetch_vehicle_data,
		trigger="interval",
		minutes=interval_minutes,
		args=[args.env_file, args.force_refresh],
		id="fetch_vehicle_data",
		replace_existing=True,
	)
	scheduler.start()
	logger.info(
		"Scheduler started — polling every %d minute(s). Press Ctrl+C to stop.",
		interval_minutes,
	)

	# Run once immediately at startup.
	fetch_vehicle_data(args.env_file, args.force_refresh)

	def _shutdown(signum, frame):  # noqa: ANN001
		logger.info("Shutting down scheduler …")
		scheduler.shutdown(wait=False)
		raise SystemExit(0)

	signal.signal(signal.SIGTERM, _shutdown)
	signal.signal(signal.SIGINT, _shutdown)

	try:
		while True:
			time.sleep(60)
	except (KeyboardInterrupt, SystemExit):
		scheduler.shutdown(wait=False)

	return 0


if __name__ == "__main__":
	raise SystemExit(main())
