"""The recovery agent: the only thing that can restart a container (Phase 8, slice 8.2).

It runs on the host, not in a container, so the Docker socket is never mounted into
any container. It does one thing: restart one of three named services.
"""
