#!/usr/bin/env sh
# Entrypoint of the Docker image.
#   (no argument)  run the manager: index the data on disk, serve SPARQL on 7016 and the
#                  manager API on 7017
#   true           only fetch fresh data from DBLP, then exit. The manager does the same,
#                  and re-indexes afterwards, with POST /refresh.
set -e
if [ "$1" = true ] ; then
    exec qlever get-data
fi
# exec: the manager becomes the container's main process, receives the stop signal and
# passes it on to QLever (which ignores it if it is the main process itself).
exec python3 -m manager
