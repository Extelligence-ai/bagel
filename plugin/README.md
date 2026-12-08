# Bagel skills

This plugin provides four workflows for sessions that already have Bagel tools.
If a required tool is unavailable, the workflow stops and identifies the missing tool.

| Workflow | Tools used |
| --- | --- |
| Triage recorded logs | `describe_data_source`, `describe_topic`, `query_messages` |
| Build and run pipelines | `describe_data_source`, `describe_topic`, `preview_pipeline`, `list_pipeline_capabilities`, `save_pipeline`, `run_pipeline`, `run_pipeline_batch` |
| Manage live recordings | `list_live_topics`, `subscribe_live_topics`, `unsubscribe_live_topics` |
| Export visualizations and datasets | `export_for_rerun`, `export_for_lichtblick`, `export_for_plotjuggler`, `export_for_lerobot` |
