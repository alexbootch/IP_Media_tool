"""Permissions shared by individual graph edits and preset transactions."""


def can_add_node_type(actor, node_type):
    """Check whether the account can add instances of this type."""
    return actor["role"] == "admin" or (
        actor["role"] == "operator" and node_type in actor["allowed_node_types"]
    )


def manages_node(actor, config):
    """Check whether the account can change or remove this instance's configuration."""
    return actor["role"] == "admin" or (
        config.get("created_by") == actor["id"] and can_add_node_type(actor, config["type"])
    )
