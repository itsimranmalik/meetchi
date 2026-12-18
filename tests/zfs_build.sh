#!/bin/bash
# Builds ZFS pools with the real OpenZFS tools, then tests Meetchi on the disk images. Needs root.
set -x
W=/tmp/zfs; O=$PWD/out; mkdir -p $W $O
M="python3 $PWD/meetchi.py"
img() { truncate -s ${2:-300M} $W/$1.img; echo $W/$1.img; }
test_it() {   # name manifest disks...
  n=$1; man=$2; shift 2
  first=$1; shift; also=""; for d in "$@"; do also="$also --also $d"; done
  $M scan $first $also > $O/$n-scan.txt 2>&1
  rm -rf $W/r-$n; timeout 1800 $M recover $first $W/r-$n $also > $O/$n-recover.txt 2>&1
  echo "$n: $(python3 $PWD/tests/nas_verify.py $man $W/r-$n)" | tee -a $O/results.txt
}
pool() {      # name mode manifest vdev spec...
  p=$1; mode=$2; man=$3; shift 3
  zpool create -f -o ashift=12 -O mountpoint=/$p $p "$@" || { echo "$p: zpool create failed" >> $O/results.txt; return 1; }
  if [ "$mode" = zfs ]; then
    for alg in lz4 zstd gzip lzjb zle; do zfs create -o compression=$alg $p/compressed-$alg; done
  fi
  python3 tests/nas_populate.py /$p $man $mode
  zpool status $p >> $O/zpool-status.txt
  zfs list -t all -r $p >> $O/zfs-list.txt
  zpool export $p
}

# 1. TrueNAS style: one whole disk (GPT made by zpool), datasets with every compression, a snapshot, deleted files
L=$(losetup -fP --show $(img t1 600M))
pool tank zfs $O/tank.json $L && losetup -d $L
test_it truenas-single $O/tank.json $W/t1.img

# 2. Mirror of two; recover from one disk
pool mir plain $O/mir.json mirror $(img m1) $(img m2)
test_it mirror-one-disk $O/mir.json $W/m1.img

# 3. RAID-Z1 of three, many files; then with one disk missing
pool rz1 many $O/rz1.json raidz1 $(img z1a) $(img z1b) $(img z1c)
test_it raidz1 $O/rz1.json $W/z1a.img $W/z1b.img $W/z1c.img
test_it raidz1-missing $O/rz1.json $W/z1a.img $W/z1c.img

# 4. RAID-Z2 of four, one missing
pool rz2 plain $O/rz2.json raidz2 $(img z2a) $(img z2b) $(img z2c) $(img z2d)
test_it raidz2-missing $O/rz2.json $W/z2a.img $W/z2b.img $W/z2d.img

# 4b. RAID-Z3 of five, one missing
pool rz3 plain $O/rz3.json raidz3 $(img z3a) $(img z3b) $(img z3c) $(img z3d) $(img z3e)
test_it raidz3-missing $O/rz3.json $W/z3a.img $W/z3c.img $W/z3d.img $W/z3e.img

# 5. Two disks striped (two top level vdevs)
pool str plain $O/str.json $(img s1) $(img s2)
test_it stripe $O/str.json $W/s1.img $W/s2.img

cat $O/results.txt
mkdir -p $O/img; for f in z1a z1b z1c z2a z2b z2c z2d t1; do gzip -1 -c $W/$f.img > $O/img/$f.img.gz; done
