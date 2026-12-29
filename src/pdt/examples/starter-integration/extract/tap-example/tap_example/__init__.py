"""Reads customers from a CSV file. Read your system here instead: for a REST API,
use singer_sdk.RESTStream, which also does the paging and the retries.
"""

from __future__ import annotations

import csv
from datetime import datetime

from singer_sdk import Stream, Tap
from singer_sdk import typing as th


class Customers(Stream):
    name = "customers"
    primary_keys = ["id"]
    replication_key = "updated_at"
    schema = th.PropertiesList(
        th.Property("id", th.IntegerType),
        th.Property("name", th.StringType),
        th.Property("email", th.StringType),
        th.Property("updated_at", th.DateTimeType),
    ).to_dict()

    def get_records(self, context):
        bookmark = self.get_starting_timestamp(context)
        with open(self.config["path"], newline="", encoding="utf-8") as file:
            for row in csv.DictReader(file):
                if bookmark is None or datetime.fromisoformat(row["updated_at"]) >= bookmark:
                    yield {**row, "id": int(row["id"])}


class TapExample(Tap):
    name = "tap-example"
    config_jsonschema = th.PropertiesList(
        th.Property("path", th.StringType, required=True),
    ).to_dict()

    def discover_streams(self):
        return [Customers(self)]
