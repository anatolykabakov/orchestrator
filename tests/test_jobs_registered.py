import os
import unittest

import yaml

from orchestrator.core import registry

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class JobsRegistered(unittest.TestCase):
    def test_every_job_pipeline_is_registered(self):
        """Пайплайн каждой джобы из config/jobs.yaml есть в реестре после load_all (22.11: node-health падал
        «нет агента», модуль не был вписан в agents/care/__init__.py)."""
        registry.load_all("orchestrator.agents")
        with open(os.path.join(HERE, "config", "jobs.yaml"), encoding="utf-8") as f:
            jobs = yaml.safe_load(f)
        jobs = jobs.get("jobs", jobs) if isinstance(jobs, dict) else jobs
        items = jobs.items() if isinstance(jobs, dict) else [(j.get("name"), j) for j in jobs]
        missing = [
            (n, j["pipeline"])
            for n, j in items
            if isinstance(j, dict) and j.get("pipeline") and j["pipeline"] not in registry.list_pipelines()
        ]
        self.assertEqual(missing, [])
