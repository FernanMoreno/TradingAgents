"""Paper/live order execution behind a deterministic risk gate.

The graph decides; this package validates and routes. Nothing here imports the
graph, and the graph never imports this package (see ``.importlinter``).
"""
