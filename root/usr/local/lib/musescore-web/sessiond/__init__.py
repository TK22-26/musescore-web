"""MuseScore Web session manager: a MuseScore instance of its own for every browser tab.

Started by s6 as /usr/local/bin/musescore-web-sessiond. main.py wires the parts together:

config         the environment, validated at start
layout         where instances keep their runtime, state and data directories
instances      lifecycle, admission, spare, monitoring, stop and re-adoption of instances
processes      the instance launcher, its output relay, signals and leftover processes
selkies        an instance's Selkies server, asked over its Unix socket
session_file   which scores an instance has open, from MuseScore's session file
profile        the MuseScore profile carried into and out of instances, rescue and archive
http_api       the HTTP interface nginx forwards to: the API, the pages and their assets
"""
