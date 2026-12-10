"""Read-only investigation tools for the SOC triage agent.

Each tool is a plain function that returns a JSON-serializable dict with a
"source" field. Errors are returned as data, never raised, because the caller
will eventually be an LLM that has to read them.
"""
