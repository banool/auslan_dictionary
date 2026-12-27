#!/bin/bash

# Scrapes the signbank one letter at a time with automatic resume support.
#
# Usage:
#   uv run ./incremental_scrape.sh            # Start fresh or resume from last checkpoint
#   uv run ./incremental_scrape.sh --fresh    # Force a fresh start (ignore any existing progress)
#   uv run ./incremental_scrape.sh --from d   # Start/resume from letter 'd'
#
# The script automatically saves progress after each letter, so if it crashes
# or you need to stop it, you can just run it again to resume.

if [ -z "$UV" ]; then
    echo "ERROR: Run this with uv."
    exit 1
fi

set -e

cd "$(dirname "$0")"

# Parse arguments.
FRESH=false
START_FROM=""

while [[ $# -gt 0 ]]; do
    case $1 in
        --fresh)
            FRESH=true
            shift
            ;;
        --from)
            START_FROM="$2"
            shift 2
            ;;
        *)
            echo "Unknown option: $1"
            echo "Usage: $0 [--fresh] [--from LETTER]"
            exit 1
            ;;
    esac
done

# State file tracks which letters we've completed.
STATE_FILE="scrape_state.txt"
PROGRESS_FILE="scrape_progress.json"
# One file per letter saying what was scraped and what could not be. It is
# kept with the state file so a resumed scrape can still be summed up.
STATS_DIR="scrape_stats"

# Initialize state.
if [ "$FRESH" = true ] || [ ! -f "$STATE_FILE" ]; then
    echo "Starting fresh scrape..."
    cp ../assets/data/data.json "$PROGRESS_FILE"
    rm -f "$STATE_FILE"
    touch "$STATE_FILE"
    rm -rf "$STATS_DIR"
else
    echo "Resuming from previous state..."
    if [ ! -f "$PROGRESS_FILE" ]; then
        echo "Warning: State file exists but progress file is missing. Starting fresh."
        cp ../assets/data/data.json "$PROGRESS_FILE"
        rm -f "$STATE_FILE"
        touch "$STATE_FILE"
        rm -rf "$STATS_DIR"
    fi
fi
mkdir -p "$STATS_DIR"

# Determine which letters have already been completed.
COMPLETED_LETTERS=$(cat "$STATE_FILE" 2>/dev/null | tr '\n' ' ')
echo "Already completed letters: ${COMPLETED_LETTERS:-none}"

# Track statistics.
TOTAL_SUCCESS=0
TOTAL_FAILED=0
FAILED_LETTERS=""
# The letters this run is answerable for: all of them, or with --from the
# ones from that letter on.
EXPECTED_LETTERS=""
STOPPED_AT=""

for l in {a..z}; do
    # Skip if we should start from a specific letter.
    if [ -n "$START_FROM" ] && [[ "$l" < "$START_FROM" ]]; then
        echo "Skipping letter $l (starting from $START_FROM)"
        continue
    fi
    EXPECTED_LETTERS="${EXPECTED_LETTERS} $l"

    # Skip if already completed (unless --from was specified, which overrides).
    if [ -z "$START_FROM" ] && grep -q "^${l}$" "$STATE_FILE" 2>/dev/null; then
        echo "Skipping letter $l (already completed)"
        continue
    fi

    echo ""
    echo "========================================"
    echo "Processing letter: $l"
    echo "========================================"

    # Try up to 3 times for each letter.
    SUCCESS=false
    for attempt in 1 2 3; do
        echo "Attempt $attempt for letter $l..."

        if python scrape_signbank.py -d \
            --output-file "next_${l}.json" \
            --existing-file "$PROGRESS_FILE" \
            --letters "$l" \
            --stats-file "$STATS_DIR/${l}.json" \
            --categories-file ../assets/data/categories.json; then

            # Success - update progress file and state.
            mv "next_${l}.json" "$PROGRESS_FILE"
            echo "$l" >> "$STATE_FILE"
            echo "Successfully scraped letter $l"
            SUCCESS=true
            TOTAL_SUCCESS=$((TOTAL_SUCCESS + 1))
            break
        else
            echo "Attempt $attempt failed for letter $l"
            rm -f "next_${l}.json" "$STATS_DIR/${l}.json"

            if [ $attempt -lt 3 ]; then
                echo "Waiting 30 seconds before retry..."
                sleep 30
            fi
        fi
    done

    if [ "$SUCCESS" = false ]; then
        # The run fails whenever a letter is missing, so going on to the other
        # letters would only put load on Signbank for a result that is thrown
        # away. Run this script again to pick up from this letter.
        echo "ERROR: All attempts failed for letter $l, stopping here."
        TOTAL_FAILED=$((TOTAL_FAILED + 1))
        FAILED_LETTERS="${FAILED_LETTERS} $l"
        STOPPED_AT="$l"
        break
    fi
done

# The letters after the one that failed were never tried.
if [ -n "$STOPPED_AT" ]; then
    for l in {a..z}; do
        if [[ "$l" > "$STOPPED_AT" ]]; then
            EXPECTED_LETTERS="${EXPECTED_LETTERS} $l"
        fi
    done
fi

echo ""
echo "========================================"
echo "Scraping complete!"
echo "========================================"
echo "Successful letters: $TOTAL_SUCCESS"
echo "Failed letters: $TOTAL_FAILED"

if [ -n "$FAILED_LETTERS" ]; then
    echo "Letters that failed:$FAILED_LETTERS"
    echo ""
    echo "To carry on from there once the cause is dealt with:"
    echo "  uv run ./incremental_scrape.sh"
fi

# Copy final result to expected output file.
cp "$PROGRESS_FILE" all_letters.json

echo ""
echo "Output written to all_letters.json"

# Say whether the scrape covered the site, and fail if it did not. A letter
# that failed, or pages that could not be read, leave the old entries in the
# output, so without this an incomplete scrape ends as "no new data" and
# passes.
# shellcheck disable=SC2086
if ! python scrape_summary.py --stats-dir "$STATS_DIR" --letters $EXPECTED_LETTERS; then
    echo ""
    echo "ERROR: The scrape was incomplete (see above). all_letters.json holds"
    echo "the old entries for whatever was missed, so do not move it into place."
    exit 1
fi

echo "If everything looks good, run: ./move_data.sh"
