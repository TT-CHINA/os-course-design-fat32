"""
make_image.py  ——  生成一个测试用 FAT32 磁盘镜像
====================================================

纯 Python 手工格式化一个 FAT32 卷（不依赖 mkfs / newfs_msdos），
并预置一些目录和文件，供 fat32.py / gui.py 演示。

用法:
    python make_image.py [输出文件=test_fat32.img] [大小MB=64]

说明:
  * FAT32 规范要求数据区簇数 >= 65525，因此我们用较小的每簇扇区数
    也会得到 6 万多个簇，正好用来演示“磁盘块空闲状态”位图。
  * 生成后可以：
        - 在本工具/GUI 里直接打开这个 .img
        - 或在 macOS 下 `hdiutil attach test_fat32.img` 挂载查看，
          验证我们自己解析的结果与系统一致。
"""

import struct
import sys
import os

FAT_EOC = 0x0FFFFFFF


def make_fat32(path, size_mb=64):
    bytes_per_sector    = 512
    sectors_per_cluster = 1                     # 512B/簇 -> 簇数多，位图更好看
    reserved_sectors    = 32
    num_fats            = 2
    root_cluster        = 2

    total_sectors = (size_mb * 1024 * 1024) // bytes_per_sector

    # 估算 FAT 大小：需要覆盖数据区所有簇的表项(每项4字节)
    # 迭代求解 fat_size
    fat_size = 1
    for _ in range(100):
        data_sectors = total_sectors - reserved_sectors - num_fats * fat_size
        clusters = data_sectors // sectors_per_cluster
        needed_fat_bytes = (clusters + 2) * 4
        new_fat_size = (needed_fat_bytes + bytes_per_sector - 1) // bytes_per_sector
        if new_fat_size == fat_size:
            break
        fat_size = new_fat_size

    data_start = reserved_sectors + num_fats * fat_size
    data_sectors = total_sectors - data_start
    total_clusters = data_sectors // sectors_per_cluster
    if total_clusters < 65525:
        raise ValueError(f"簇数 {total_clusters} < 65525，请增大镜像尺寸(>=32MB)")

    print(f"创建 FAT32 镜像: {path}")
    print(f"  总大小        : {size_mb} MB ({total_sectors} 扇区)")
    print(f"  每簇扇区       : {sectors_per_cluster}  (簇大小 "
          f"{sectors_per_cluster*bytes_per_sector} B)")
    print(f"  每FAT扇区      : {fat_size}")
    print(f"  数据起始扇区   : {data_start}")
    print(f"  总簇数        : {total_clusters}")

    # ---- 分配整个文件 ----
    with open(path, "wb") as f:
        f.truncate(total_sectors * bytes_per_sector)

        # ---------- 引导扇区(BPB) ----------
        boot = bytearray(bytes_per_sector)
        boot[0:3] = b"\xEB\x58\x90"                       # jmp
        boot[3:11] = b"MSDOS5.0"
        struct.pack_into("<H", boot, 11, bytes_per_sector)
        boot[13] = sectors_per_cluster
        struct.pack_into("<H", boot, 14, reserved_sectors)
        boot[16] = num_fats
        struct.pack_into("<H", boot, 17, 0)               # root_entry_count=0
        struct.pack_into("<H", boot, 19, 0)               # total_sec16=0
        boot[21] = 0xF8                                    # media
        struct.pack_into("<H", boot, 22, 0)               # fat_size16=0
        struct.pack_into("<H", boot, 24, 63)              # sectors/track
        struct.pack_into("<H", boot, 26, 255)             # heads
        struct.pack_into("<I", boot, 28, 0)               # hidden
        struct.pack_into("<I", boot, 32, total_sectors)
        struct.pack_into("<I", boot, 36, fat_size)
        struct.pack_into("<H", boot, 40, 0)               # ext_flags
        struct.pack_into("<H", boot, 42, 0)               # fs_version
        struct.pack_into("<I", boot, 44, root_cluster)
        struct.pack_into("<H", boot, 48, 1)               # FSInfo sector
        struct.pack_into("<H", boot, 50, 6)               # backup boot
        boot[64] = 0x80                                   # drive number
        boot[66] = 0x29                                   # ext boot sig
        struct.pack_into("<I", boot, 67, 0x12345678)      # volume id
        boot[71:82] = b"NO NAME    "                      # volume label
        boot[82:90] = b"FAT32   "
        struct.pack_into("<H", boot, 510, 0xAA55)
        f.seek(0)
        f.write(boot)
        # 备份引导扇区
        f.seek(6 * bytes_per_sector)
        f.write(boot)

        # ---------- FSInfo 扇区 ----------
        fsinfo = bytearray(bytes_per_sector)
        struct.pack_into("<I", fsinfo, 0, 0x41615252)     # lead sig
        struct.pack_into("<I", fsinfo, 484, 0x61417272)   # struct sig
        struct.pack_into("<I", fsinfo, 488, total_clusters - 1)  # free count
        struct.pack_into("<I", fsinfo, 492, 3)            # next free
        struct.pack_into("<I", fsinfo, 508, 0xAA550000)
        f.seek(1 * bytes_per_sector)
        f.write(fsinfo)

        # ---------- 初始化 FAT 表 ----------
        # FAT[0]=media/EOC, FAT[1]=EOC, FAT[2]=EOC(根目录占1簇)
        fat = bytearray(fat_size * bytes_per_sector)
        struct.pack_into("<I", fat, 0, 0x0FFFFF00 | 0xF8)
        struct.pack_into("<I", fat, 4, 0x0FFFFFFF)
        struct.pack_into("<I", fat, 8, FAT_EOC)           # 根目录簇=2 -> EOC
        for i in range(num_fats):
            f.seek((reserved_sectors + i * fat_size) * bytes_per_sector)
            f.write(fat)

        # ---------- 根目录：写一个卷标项 ----------
        root_dir = bytearray(sectors_per_cluster * bytes_per_sector)
        vol = bytearray(32)
        vol[0:11] = b"MY USB DISK"
        vol[11] = 0x08                                    # volume id attr
        root_dir[0:32] = vol
        root_lba = data_start + (root_cluster - 2) * sectors_per_cluster
        f.seek(root_lba * bytes_per_sector)
        f.write(root_dir)

    print("镜像创建完成（空卷 + 卷标）。")


def populate(path):
    """用 fat32.py 的写盘接口往镜像里放几个文件/目录，演示解析。"""
    import fat32
    fs = fat32.open_volume(path, writable=True)
    root = fs.boot.root_cluster

    # 顶层文件
    fs.create_file(root, "HELLO.TXT",
                   "Hello FAT32! 这是一个测试文件。\n".encode("utf-8"))
    fs.create_file(root, "readme_长文件名演示.md",
                   ("# FAT32 浏览器测试\n\n这个文件名超过 8.3，"
                    "用来演示长文件名(LFN)解析。\n").encode("utf-8"))
    # 一个较大的文件（跨多个簇）
    big = ("0123456789ABCDEF" * 4 + "\n").encode() * 200   # ~13KB，占多个 512B 簇
    fs.create_file(root, "BIGFILE.DAT", big)

    # 子目录 + 目录内文件（演示目录树的层级）
    sub = fs.create_dir(root, "文档DOCS")
    fs.create_file(sub, "note.txt", "子目录里的文件。\n".encode("utf-8"))
    fs.create_file(sub, "data.csv", b"id,name,score\n1,alice,95\n2,bob,88\n")
    subsub = fs.create_dir(sub, "IMAGES")
    fs.create_file(subsub, "readme.txt", b"nested directory demo\n")

    fs.close()
    print("已写入示例: HELLO.TXT, readme_长文件名演示.md, BIGFILE.DAT, "
          "文档DOCS/(note.txt, data.csv, IMAGES/readme.txt)")


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "test_fat32.img"
    size = int(sys.argv[2]) if len(sys.argv) > 2 else 64
    # 确保能 import 同目录的 fat32
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    make_fat32(out, size)
    populate(out)
    print(f"\n完成！可以运行:  python gui.py {out}")
