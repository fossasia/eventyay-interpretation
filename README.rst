Eventyay Interpretation
=======================

This repository contains the `eventyay`_ plugin for integrating the `fossasia/voxbento`_ live interpretation console.

It allows Eventyay organizers to seamlessly connect their events to a VoxBento instance, enabling live interpretation of video streams, language selection, and live captions.

Development setup
-----------------

1. Make sure that you have a working `eventyay development setup`_.

2. Clone this repository, e.g., to ``local/eventyay-interpretation``.

3. Activate the `virtual environment <https://github.com/fossasia/eventyay?tab=readme-ov-file#getting-started>`_ you use for eventyay development.

4. Execute ``uv pip install -e .`` within this directory to register this application with the eventyay plugin registry.

5. Execute ``make`` within this directory to compile translations.

6. Restart your local eventyay server. You can now use the plugin from this repository for your events by enabling it in
   the 'plugins' tab in the settings.

Connect to VoxBento
-------------------

An administrator does this once per server:

1. In VoxBento, create an app in the developer dashboard (``/developer``). Its redirect URI is the address of your
   eventyay followed by ``/interpretation/voxbento/oauth/callback/``.
2. In eventyay's global settings, enter the VoxBento base URL, the client ID and the client secret.

By default, the VoxBento event needs the same slug. Give the connecting account the *Event owner* role for the
whole event on its *Team* page. A room coordinator cannot grant all the required permissions.
Only add a confidential client to ``OAUTH_TRUSTED_CLIENT_IDS`` if you trust that server to check organizers for
every event slug. Trusted clients can create events and grant ownership.

Enable the plugin, then open *Video → Interpretation → Services*. Review your eventyay teams first. During setup
the active members who can change this event's settings are added as VoxBento event owners. Removing access in
eventyay does not remove those roles in VoxBento.

Choose *Connect* and check the account and event before approving. On the VoxBento authorization page,
choose *Switch account* if you see the wrong account.
After authorization, check Services for room and webhook setup. A cancelled or incomplete authorization leaves
the current connection in place.

To run both on one machine, give VoxBento another port than 8000 and set ``ENVIRONMENT=development`` in its ``.env``. If
eventyay runs in Docker Desktop, still enter ``http://localhost:<port>`` as the base URL: the browser needs that address,
and the plugin finds the way out of the container by itself. It sends those requests to ``host.docker.internal``, so a
local VoxBento served over HTTPS needs a certificate that is trusted in the container and also covers that name.

This plugin has CI set up to enforce a few code style rules. To check locally, you need ruff installed::

    pip install ruff

To check your plugin for rule violations, run::

    ruff check .
    ruff format --check .

You can auto-fix many of these issues by running::

    ruff check . --fix
    ruff format .

To automatically check for these issues before you commit, you can run ``.install-hooks``.


License
-------


Copyright 2026 FOSSASIA

Released under the terms of the Apache License 2.0



.. _eventyay: https://github.com/fossasia/eventyay
.. _fossasia/voxbento: https://github.com/fossasia/voxbento
.. _eventyay development setup: https://github.com/fossasia/eventyay?tab=readme-ov-file#getting-started
