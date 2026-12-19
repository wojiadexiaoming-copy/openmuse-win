"""AlterEgo Video Pipeline Package.
"""
from .pipeline import VideoPipeline
from .config import load_pipeline_config, save_pipeline_config

__all__ = ["VideoPipeline", "load_pipeline_config", "save_pipeline_config"]
