#!/bin/bash
# Makes test videos with ffmpeg, cuts each one off mid-recording (no index), repairs it with a
# reference video from the same "camera", and checks every frame lands where the original had it.
set -e
H=$(cd "$(dirname "$0")" && pwd)
T=${1:-/tmp/vidtest}; mkdir -p $T; cd $T
mk() { ffmpeg -v error -y -f lavfi -i "testsrc2=s=640x360:r=30$4" -f lavfi -i "sine=f=$5:sample_rate=48000" -ac $3 -t $2 $6 "$1"; }
for c in "h264:mp4:2:-c:v libx264 -bf 0 -g 30 -pix_fmt yuv420p -c:a aac -b:a 128k" \
         "hevc:mp4:2:-c:v libx265 -x265-params bframes=0:log-level=none -pix_fmt yuv420p -tag:v hvc1 -c:a aac -b:a 128k" \
         "bframes:mp4:2:-c:v libx264 -bf 3 -g 30 -pix_fmt yuv420p -c:a aac -b:a 128k" \
         "mono:mp4:1:-c:v libx264 -bf 0 -pix_fmt yuv420p -c:a aac -b:a 64k" \
         "pcm:mov:2:-c:v libx264 -bf 0 -pix_fmt yuv420p -c:a pcm_s16le" \
         "prores:mov:2:-c:v prores_ks -profile:v 2 -c:a pcm_s16le" \
         "proresaac:mov:2:-c:v prores_ks -profile:v 0 -c:a aac -b:a 128k" \
         "av1svt:mp4:2:-c:v libsvtav1 -preset 12 -g 30 -svtav1-params log-level=0 -pix_fmt yuv420p -c:a aac -b:a 128k" \
         "av1aom:mp4:2:-c:v libaom-av1 -cpu-used 8 -row-mt 1 -g 30 -lag-in-frames 0 -c:a aac -b:a 128k"; do
  IFS=: read n e ch opts <<< "$c"
  mk ref_$n.$e 6 $ch "" 440 "$opts"
  mk full_$n.$e 15 $ch ",hue=h=90" 660 "$opts"
  python3 $H/video_break.py full_$n.$e broken_$n.$e 0.6
  python3 $H/../meetchi.py repair-video broken_$n.$e ref_$n.$e fixed_$n.$e > /dev/null
  echo "$n:"; python3 $H/video_compare.py full_$n.$e fixed_$n.$e broken_$n.$e
done
