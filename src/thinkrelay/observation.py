def observation_scope(run_id, begin_ns, end_ns, records):
    """Classify the provenance of profile evidence for one invocation."""
    if type(run_id) is not str or run_id in ("", "unknown"):
        return "unverified"
    if type(begin_ns) is not int or type(end_ns) is not int:
        return "unverified"
    if not 0 < begin_ns < end_ns:
        return "unverified"
    if type(records) is not list or len(records) not in (1, 2):
        return "unverified"

    for record in records:
        if type(record) is not dict or len(record) != 6:
            return "unverified"
        for key in ("run_id", "source", "vendor", "model", "effort"):
            value = record.get(key)
            if type(value) is not str or value in ("", "unknown"):
                return "unverified"
        at_ns = record.get("at_ns")
        if type(at_ns) is not int or at_ns <= 0:
            return "unverified"
        if record["run_id"] != run_id:
            return "unverified"

    first = records[0]
    if len(records) == 1:
        if first["source"] == "api_request" and begin_ns <= first["at_ns"] <= end_ns:
            return "request"
        return "unverified"

    second = records[1]
    if (
        first["source"] == "thread/start"
        and second["source"] == "thread/read"
        and first["at_ns"] <= begin_ns
        and second["at_ns"] >= end_ns
        and all(first[key] == second[key] for key in ("vendor", "model", "effort"))
    ):
        return "thread"
    return "unverified"
