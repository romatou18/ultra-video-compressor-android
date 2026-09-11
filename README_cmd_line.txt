Parameters

┌───────────────────────┬─────────────────────────────┬────────────────────────┬───────────────────────┬──────────────────┐
│         flag          │           default           │      safe example      │ old-behaviour example │   non-default?   │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --root                │ ~/…/phone/sd                │ ~/…/phone/sd/DCIM      │ ~/…/phone/sd          │ safe only        │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --out-dir             │ none                        │ ~/…/phone/compressed   │ —                     │ safe only        │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --in-place            │ off                         │ —                      │ on                    │ old only         │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --push                │ off                         │ —                      │ on                    │ old only         │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --sd-base             │ /storage/7D57-5762          │ —                      │ /storage/7D57-5762    │ must match phone │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --sidecar-dir         │ <base>/_metadata            │ …/compressed/_sidecars │ ~/…/phone/_sidecars   │ both             │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --work-dir            │ system tmp                  │ /var/tmp/vcomp         │ /var/tmp/vcomp        │ both             │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --log                 │ <base>/processed_videos.log │ …/compressed/done.log  │ (same as default)     │ safe only        │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --min-size            │ 40M (binary)                │ 25M                    │ 40M                   │ safe only        │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --min-bitrate         │ 10M (decimal)               │ 8M                     │ 10M                   │ safe only        │
├───────────────────────┼─────────────────────────────┼────────────────────────┼───────────────────────┼──────────────────┤
│ --cq                  │ 24                          │ 26                     │ 24                    │ safe only        │
├───────────────────────┼─────────────────────────────┼──────────────────────────────────────┤
│ --audio-bitrate       │ 192k                        │ 160k                   │ 192k                  │ safe only        │
├───────────────────────┼─────────────────────────────┼──────────────────────────────────────┤
│ --encoder             │ auto                        │ nvenc                  │ nvenc                 │ both             │
├───────────────────────┼─────────────────────────────┼──────────────────────────────────────┤
│ --limit               │ none                        │ 50                     │ —                     │ safe only        │
├───────────────────────┼─────────────────────────────┼──────────────────────────────────────┤
│ --allow-metadata-loss │ off                         │ —                      │ —                     │ leave off        │
└───────────────────────┴─────────────────────────────┴──────────────────────────────────────┘

The old-behaviour column repeats the defaults for --min-size/--min-bitrate/--cse defaults are your old script's values — overriding them would stop it being a faithful reproduction. --sd-base likewise has to stay correct for the phone.

Safe (non-destructive)

cd /home/romain/dev/labs/videocompressor

./recompress.py \

  --out-dir       ~/Documents/Perso/phone/compressed \
  --sidecar-dir   ~/Documents/Perso/phone/compressed/_sidecars \
  --work-dir      /var/tmp/vcomp \
  --log           ~/Documents/Perso/phone/compressed/done.log \
  --min-size      25M \
  --min-bitrate   8M \
  --cq            26 \
  --audio-bitrate 160k \
  --encoder       nvenc \
  --limit         50

Old behaviour (overwrite + push to phone)

./recompress.py \
  --root          ~/Documents/Perso/phone/sd \
  --in-place \
  --push \
  --sd-base       /storage/7D57-5762 \
  --sidecar-dir   ~/Documents/Perso/phone/_sidecars \
  --work-dir      /var/tmp/vcomp \
  --log           ~/Documents/Perso/phone/sd/processed_videos.log \
  --min-size      40M \
  --min-bitrate   10M \
  --cq            24 \
  --audio-bitrate 192k \
  --encoder       nvenc
