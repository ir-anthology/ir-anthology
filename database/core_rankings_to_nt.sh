#!/usr/bin/env bash
# Turn core_rankings.tsv into N-Triples on the DBLP stream nodes:
#   <stream> ex:coreRank "A*" ; ex:coreRankEdition "ICORE2026" .
# Called by get_data.py. Can also be run on its own to update only the rankings
# (no DBLP re-download): run it, then restart the database, which re-indexes
# everything under data/*/*.nt.
#
#   ./core_rankings_to_nt.sh [tsv] [output .nt]
#   defaults: core_rankings.tsv  ->  ${DATA_PATH:-data}/rankings/core_rankings.nt
set -euo pipefail

in="${1:-core_rankings.tsv}"
out="${2:-${DATA_PATH:-data}/rankings/core_rankings.nt}"
mkdir -p "$(dirname "$out")"

# Columns: stream, core_id, core_acronym, core_title, edition, rank (first line = header).
# Rank and edition are copied verbatim from the CORE lists; only " and \ are escaped.
awk -F'\t' '
  { sub(/\r$/, "") }
  NR == 1 || $0 == "" { next }
  NF != 6 || $1 !~ /^https:\/\/dblp\.org\/streams\// || $5 == "" || $6 == "" {
    printf "core_rankings: bad line %d: %s\n", NR, $0 > "/dev/stderr"; bad = 1; next
  }
  function lit(s) { gsub(/\\/, "\\\\", s); gsub(/"/, "\\\"", s); return "\"" s "\"" }
  {
    printf "<%s> <https://ir.webis.de/kg#coreRank> %s .\n", $1, lit($6)
    printf "<%s> <https://ir.webis.de/kg#coreRankEdition> %s .\n", $1, lit($5)
  }
  END { exit bad }
' "$in" > "$out"

echo "core_rankings: wrote $(wc -l < "$out") triples to $out"
