"""Adds each record to a local file. Send it to your system here instead."""

from __future__ import annotations

import json

from singer_sdk import Target
from singer_sdk import typing as th
from singer_sdk.sinks import RecordSink


class ExampleSink(RecordSink):
    def process_record(self, record, context):
        with open(self.config["path"], "a", encoding="utf-8") as file:
            file.write(json.dumps(record) + "\n")


class TargetExample(Target):
    name = "target-example"
    default_sink_class = ExampleSink
    config_jsonschema = th.PropertiesList(
        th.Property("path", th.StringType, required=True),
    ).to_dict()
