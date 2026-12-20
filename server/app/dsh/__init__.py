"""Install DeepSeek Harness (dsh) plugins, as DSH's plugin market does, and use their tools in the assistant.

sources.py index sources (format 1), direct lookups (npm, Git), versions and compatibility
semver.py  npm version ranges, for DSH's compatibility check
store.py   download and review, install and remove
bridge.py  Node processes and the Agno Toolkit made from installed packages
api.py     admin endpoints (mounted by app/admin_api.py)
runner.mjs the Node host shim that loads one package
"""
