#!/usr/bin/env python3
"""
Scrape Slovenian fuel prices from goriva.si API and store in InfluxDB.

Usage:
    python scrape_goriva.py

Environment variables:
    INFLUXDB_URL - InfluxDB URL (default: http://localhost:8086)
    INFLUXDB_TOKEN - InfluxDB API token (required)
    INFLUXDB_ORG - InfluxDB organization (default: homelab)
    INFLUXDB_BUCKET - InfluxDB bucket (default: fuel-prices)
    LOG_LEVEL - Logging level (default: INFO)
    DRY_RUN - If set to "true", only print data without writing to InfluxDB
"""

import json
import logging
import os
import sys
from collections import defaultdict
from datetime import datetime
from typing import Any

import requests
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

# API endpoints
GORIVA_BASE_URL = "https://goriva.si/api/v1"
SEARCH_URL = f"{GORIVA_BASE_URL}/search/"
FRANCHISE_URL = f"{GORIVA_BASE_URL}/franchise/"
FUEL_URL = f"{GORIVA_BASE_URL}/fuel/"

# InfluxDB configuration
INFLUXDB_URL = os.environ.get("INFLUXDB_URL", "http://localhost:8086")
INFLUXDB_TOKEN = os.environ.get("INFLUXDB_TOKEN", "")
INFLUXDB_ORG = os.environ.get("INFLUXDB_ORG", "homelab")
INFLUXDB_BUCKET = os.environ.get("INFLUXDB_BUCKET", "fuel-prices")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"

# Logging setup
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def fetch_all_pages(base_url: str) -> list[dict]:
    """Fetch all paginated results from goriva.si API."""
    all_results = []
    page = 1
    
    while True:
        url = f"{base_url}?format=json&page={page}"
        logger.info(f"Fetching page {page} from {url}")
        
        try:
            response = requests.get(url, timeout=30)
            response.raise_for_status()
            data = response.json()
            
            results = data.get("results", [])
            if not results:
                break
            
            all_results.extend(results)
            logger.info(f"Page {page}: fetched {len(results)} stations (total: {len(all_results)})")
            
            if not data.get("next"):
                break
            
            page += 1
            
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to fetch page {page}: {e}")
            raise
    
    logger.info(f"Total stations fetched: {len(all_results)}")
    return all_results


def fetch_franchises() -> dict[int, str]:
    """Fetch franchise mapping from API."""
    logger.info("Fetching franchise data...")
    
    try:
        response = requests.get(f"{FRANCHISE_URL}?format=json", timeout=30)
        response.raise_for_status()
        franchises = response.json()
        
        # Create mapping: pk -> name
        mapping = {f["pk"]: f["name"] for f in franchises}
        logger.info(f"Fetched {len(mapping)} franchises")
        return mapping
        
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch franchises: {e}")
        raise


def fetch_fuel_types() -> dict[str, str]:
    """Fetch fuel type mapping from API."""
    logger.info("Fetching fuel type data...")
    
    try:
        response = requests.get(f"{FUEL_URL}?format=json", timeout=30)
        response.raise_for_status()
        fuels = response.json()
        
        # Create mapping: code -> name
        mapping = {f["code"]: f["name"] for f in fuels}
        logger.info(f"Fetched {len(mapping)} fuel types")
        return mapping
        
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch fuel types: {e}")
        raise


def calculate_franchise_stats(
    stations: list[dict], franchises: dict[int, str]
) -> dict[str, dict[str, dict[str, Any]]]:
    """
    Calculate statistics per franchise and fuel type.
    
    Returns:
        dict: {franchise_name: {fuel_type: {avg, min, max, count}}}
    """
    # Structure: franchise -> fuel_type -> list of prices
    price_data = defaultdict(lambda: defaultdict(list))
    
    for station in stations:
        franchise_id = station.get("franchise")
        if franchise_id is None:
            franchise_name = "Unknown"
        else:
            franchise_name = franchises.get(franchise_id, f"Unknown-{franchise_id}")
        prices = station.get("prices", {})
        
        for fuel_type, price in prices.items():
            if price is not None and isinstance(price, (int, float)):
                price_data[franchise_name][fuel_type].append(price)
    
    # Calculate statistics
    stats = {}
    for franchise, fuels in price_data.items():
        stats[franchise] = {}
        for fuel_type, prices in fuels.items():
            if prices:
                stats[franchise][fuel_type] = {
                    "avg_price": round(sum(prices) / len(prices), 3),
                    "min_price": round(min(prices), 3),
                    "max_price": round(max(prices), 3),
                    "station_count": len(prices),
                }
    
    return stats


def write_to_influxdb(stats: dict, timestamp: datetime) -> None:
    """Write statistics to InfluxDB."""
    if DRY_RUN:
        logger.info("DRY_RUN mode: printing data instead of writing to InfluxDB")
        for franchise, fuels in stats.items():
            for fuel_type, data in fuels.items():
                logger.info(
                    f"{franchise}/{fuel_type}: avg={data['avg_price']}, "
                    f"min={data['min_price']}, max={data['max_price']}, "
                    f"count={data['station_count']}"
                )
        return
    
    if not INFLUXDB_TOKEN:
        logger.error("INFLUXDB_TOKEN not set")
        sys.exit(1)
    
    logger.info(f"Connecting to InfluxDB at {INFLUXDB_URL}")
    
    try:
        client = InfluxDBClient(
            url=INFLUXDB_URL,
            token=INFLUXDB_TOKEN,
            org=INFLUXDB_ORG,
        )
        write_api = client.write_api(write_options=SYNCHRONOUS)
        
        points = []
        for franchise, fuels in stats.items():
            for fuel_type, data in fuels.items():
                point = (
                    Point("fuel_prices")
                    .tag("franchise", franchise)
                    .tag("fuel_type", fuel_type)
                    .field("avg_price", data["avg_price"])
                    .field("min_price", data["min_price"])
                    .field("max_price", data["max_price"])
                    .field("station_count", data["station_count"])
                    .time(timestamp)
                )
                points.append(point)
        
        if points:
            write_api.write(bucket=INFLUXDB_BUCKET, record=points)
            logger.info(f"Wrote {len(points)} data points to InfluxDB")
        else:
            logger.warning("No data points to write")
        
        write_api.close()
        client.close()
        
    except Exception as e:
        logger.error(f"Failed to write to InfluxDB: {e}")
        raise


def main() -> int:
    """Main entry point."""
    logger.info("Starting goriva.si fuel price scraper")
    start_time = datetime.utcnow()
    
    try:
        # Fetch data
        stations = fetch_all_pages(SEARCH_URL)
        franchises = fetch_franchises()
        fuel_types = fetch_fuel_types()
        
        logger.info(f"Processing {len(stations)} stations from {len(franchises)} franchises")
        
        # Calculate statistics
        stats = calculate_franchise_stats(stations, franchises)
        
        # Log summary
        total_franchises = len(stats)
        total_combinations = sum(len(fuels) for fuels in stats.values())
        logger.info(
            f"Statistics calculated: {total_franchises} franchises, "
            f"{total_combinations} franchise/fuel combinations"
        )
        
        # Write to InfluxDB
        write_to_influxdb(stats, start_time)
        
        logger.info("Scraper completed successfully")
        return 0
        
    except Exception as e:
        logger.error(f"Scraper failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
