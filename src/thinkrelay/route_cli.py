"""Read a trusted routing manifest. A proposal grants no execution authority."""

from .routing import select_route
from .validation import fields, identifiers, version


def propose(config):
    version(config, "config")
    fields(config, "config", "schema_version", "policy_ref", "policy", "capabilities",
           "task", "levels", "history", "mode", "separation", "implementers")
    identifiers(config, "config", "policy_ref")
    proposal = select_route(**{k: v for k, v in config.items()
                               if k not in ("schema_version", "policy_ref")})
    return dict(proposal, policy_ref=config["policy_ref"], task_id=config["task"]["task_id"],
                separation=config["separation"])
