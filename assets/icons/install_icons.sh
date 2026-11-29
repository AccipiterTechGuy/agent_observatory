#!/bin/sh
# Install the Agent Observatory launcher icons into the user's hicolor icon theme
# so desktop entries can reference them portably as Icon=agent-observatory /
# Icon=agent-observatory-stop (a .desktop Icon= line cannot use a relative path).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
for dir in "$here"/[0-9]*; do
  size=$(basename "$dir")
  for name in agent-observatory agent-observatory-stop; do
    xdg-icon-resource install --noupdate --novendor --context apps \
      --size "$size" "$dir/$name.png" "$name"
  done
done
xdg-icon-resource forceupdate
