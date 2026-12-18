#!/bin/bash
# Builds NAS test disks with the real Linux tools, then tests Meetchi on them. Needs root.
set -x
W=/tmp/nas; O=$PWD/out; mkdir -p $W $O /mnt/v
M="python3 $PWD/meetchi.py"
disk() { truncate -s $2 $W/$1.img; losetup -fP --show $W/$1.img; }
done_with() { umount /mnt/v 2>/dev/null; vgchange -an >/dev/null 2>&1; for md in /dev/md1*; do mdadm --stop $md 2>/dev/null; done; losetup -D; sleep 1; }
test_it() {   # name manifest [disks...]
  n=$1; man=$2; shift 2
  first=$1; shift; also=""; for d in "$@"; do also="$also --also $d"; done
  $M scan $first $also > $O/$n-scan.txt 2>&1
  rm -rf $W/r-$n; $M recover $first $W/r-$n $also > $O/$n-recover.txt 2>&1
  echo "$n: $(python3 $PWD/tests/nas_verify.py $man $W/r-$n)" | tee -a $O/results.txt
}

# 1. Synology style SHR: 3 disks, system RAID1 (0.90), data RAID5 (1.2) + LVM + Btrfs with shared folders
for i in 1 2 3; do truncate -s 260M $W/shr$i.img; sgdisk -n1:2048:+40M -t1:fd00 -n2:0:+20M -t2:fd00 -n3:0:0 -t3:fd00 $W/shr$i.img; d[$i]=$(losetup -fP --show $W/shr$i.img); done
udevadm settle; sleep 1; ls -la /dev/loop*p*
mdadm --create /dev/md10 --run --metadata=0.90 --level=1 --raid-devices=3 ${d[1]}p1 ${d[2]}p1 ${d[3]}p1
mkfs.ext4 -q /dev/md10
mdadm --create /dev/md12 --run --metadata=1.2 --level=5 --raid-devices=3 --chunk=64 --homehost=DiskStation --name=2 ${d[1]}p3 ${d[2]}p3 ${d[3]}p3
mdadm --wait /dev/md12
pvcreate -q /dev/md12 && vgcreate -q vg1000 /dev/md12 && lvcreate -q -y -n lv -l 100%FREE vg1000
mkfs.btrfs -q /dev/vg1000/lv && mount /dev/vg1000/lv /mnt/v
btrfs subvolume create /mnt/v/photo; btrfs subvolume create /mnt/v/homes; mkdir -p /mnt/v/@sharesnap/photo
python3 tests/nas_populate.py /mnt/v $O/shr.json shr
done_with
test_it shr $O/shr.json $W/shr1.img $W/shr2.img $W/shr3.img
test_it shr-missing-disk $O/shr.json $W/shr1.img $W/shr3.img

# 2. RAID 1, ext4 on the whole disks; recover from one disk alone
a=$(disk r1a 120M); b=$(disk r1b 120M)
mdadm --create /dev/md13 --run --metadata=1.2 --level=1 --raid-devices=2 $a $b; mdadm --wait /dev/md13
mkfs.ext4 -q /dev/md13 && mount /dev/md13 /mnt/v && python3 tests/nas_populate.py /mnt/v $O/r1.json plain
done_with
test_it raid1-one-disk $O/r1.json $W/r1a.img

# 3. RAID 0, XFS, many files
a=$(disk r0a 200M); b=$(disk r0b 200M)
mdadm --create /dev/md14 --run --level=0 --chunk=64 --raid-devices=2 $a $b
mkfs.xfs -q -f /dev/md14 && mount /dev/md14 /mnt/v && python3 tests/nas_populate.py /mnt/v $O/r0.json many
done_with
test_it raid0-xfs $O/r0.json $W/r0a.img $W/r0b.img

# 4. RAID 10, ext4, one disk missing
for i in 1 2 3 4; do e[$i]=$(disk r10$i 80M); done
mdadm --create /dev/md15 --run --level=10 --layout=n2 --chunk=64 --raid-devices=4 ${e[1]} ${e[2]} ${e[3]} ${e[4]}; mdadm --wait /dev/md15
mkfs.ext4 -q /dev/md15 && mount /dev/md15 /mnt/v && python3 tests/nas_populate.py /mnt/v $O/r10.json plain
done_with
test_it raid10-missing $O/r10.json $W/r101.img $W/r102.img $W/r104.img

# 5. RAID 6, Btrfs, one disk missing
for i in 1 2 3 4; do e[$i]=$(disk r6$i 100M); done
mdadm --create /dev/md16 --run --level=6 --chunk=64 --raid-devices=4 ${e[1]} ${e[2]} ${e[3]} ${e[4]}; mdadm --wait /dev/md16
mkfs.btrfs -q -f /dev/md16 && mount /dev/md16 /mnt/v && python3 tests/nas_populate.py /mnt/v $O/r6.json btrfs
done_with
test_it raid6-missing $O/r6.json $W/r61.img $W/r62.img $W/r64.img

# 6. LVM striped over two disks, ext4
a=$(disk lva 120M); b=$(disk lvb 120M)
pvcreate -q $a $b && vgcreate -q vgs $a $b && lvcreate -q -y -n data -i 2 -I 64 -l 100%FREE vgs
mkfs.ext4 -q /dev/vgs/data && mount /dev/vgs/data /mnt/v && python3 tests/nas_populate.py /mnt/v $O/lvm.json plain
done_with
test_it lvm-striped $O/lvm.json $W/lva.img $W/lvb.img

# 7. Btrfs's own RAID 1 over two disks; recover from one
a=$(disk bta 300M); b=$(disk btb 300M)
mkfs.btrfs -q -f -d raid1 -m raid1 $a $b && mount $a /mnt/v && python3 tests/nas_populate.py /mnt/v $O/bt1.json btrfs
done_with
test_it btrfs-raid1-one-disk $O/bt1.json $W/bta.img

# 8. md linear, ext4
a=$(disk lina 60M); b=$(disk linb 60M)
mdadm --create /dev/md17 --run --level=linear --raid-devices=2 $a $b
mkfs.ext4 -q /dev/md17 && mount /dev/md17 /mnt/v && python3 tests/nas_populate.py /mnt/v $O/lin.json plain
done_with
test_it linear $O/lin.json $W/lina.img $W/linb.img

# 9. LVM thin pool over two disks: an ext4 thin volume and an XFS thin volume, plus a thin snapshot
a=$(disk tpa 260M); b=$(disk tpb 260M)
pvcreate -q $a $b && vgcreate -q vgthin $a $b
lvcreate -q -y --type thin-pool -l 90%FREE -n pool vgthin
lvcreate -q -y -V 300M -T vgthin/pool -n home && lvcreate -q -y -V 400M -T vgthin/pool -n media
mkfs.ext4 -q /dev/vgthin/home && mount /dev/vgthin/home /mnt/v && python3 tests/nas_populate.py /mnt/v $O/thin-home.json plain; umount /mnt/v
lvcreate -q -y -s -n home_snap vgthin/home
mkfs.xfs -q -f /dev/vgthin/media && mount /dev/vgthin/media /mnt/v && python3 tests/nas_populate.py /mnt/v $O/thin-media.json many; umount /mnt/v
lvs -a vgthin > $O/thin-lvs.txt 2>&1
done_with
test_it lvm-thin-home $O/thin-home.json $W/tpa.img $W/tpb.img
echo "lvm-thin-media: $(python3 $PWD/tests/nas_verify.py $O/thin-media.json $W/r-lvm-thin-home)" | tee -a $O/results.txt

cat $O/results.txt
cd $W && for f in *.img; do gzip -1 -c $f > $O/$f.gz; done
ls -la $O
