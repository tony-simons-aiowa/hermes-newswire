"""Python SDK entry point for the unified Hermes Newswire plugin.

The dashboard API and Desktop renderer load separately. Newswire declares
no core agent tools, hooks, or middleware.
"""

from hermes_sdk import Plugin

plugin = Plugin()
