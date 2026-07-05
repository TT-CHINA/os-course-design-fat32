"""
fat32.py  ——  FAT32 文件系统解析 / 写入核心库
================================================

本模块 **不使用** 操作系统的文件系统 API（例如 os.listdir、open("盘内路径")）
来读取 FAT32 卷的内容，而是把整个卷（磁盘镜像文件或原始设备）当成一串
连续的“扇区”，自己按 FAT32 规范逐字节解析：

    引导扇区(BPB) -> FAT 表 -> 数据区(簇) -> 目录项 -> 文件内容

课程设计要点对应关系：
    1. 文件系统物理布局      ->  BootSector / Fat32 的 first_data_sector 等
    2. 目录结构与目录项定义  ->  DirEntry / _parse_directory
    3. FAT32 实现原理        ->  read_fat_entry / get_cluster_chain
    4. 解析 U 盘目录和文件   ->  list_dir / read_file
    5. 磁盘块空闲状态        ->  fat_status_map / get_cluster_chain
    6. 直接写盘创建文件      ->  create_file / write_file_data

作者：操作系统课程设计
"""

import struct


# ---------------------------------------------------------------------------
# 磁盘属性常量（目录项 offset 11 的 attribute 字段）
# ---------------------------------------------------------------------------
ATTR_READ_ONLY = 0x01
ATTR_HIDDEN    = 0x02
ATTR_SYSTEM    = 0x04
ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_ARCHIVE   = 0x20
ATTR_LONG_NAME = 0x0F          # 长文件名(LFN)项 = RO|HIDDEN|SYSTEM|VOLUME_ID

# FAT 表项特殊值（低 28 位有效）
FAT_FREE       = 0x00000000
FAT_BAD        = 0x0FFFFFF7
FAT_EOC        = 0x0FFFFFF8    # >= 此值表示簇链结束(End Of Chain)
FAT_MASK       = 0x0FFFFFFF


class BlockDevice:
    """
    最底层的“块设备”抽象。

    它只负责按 **扇区** 读写原始字节，完全不理解 FAT32。
    可以打开一个磁盘镜像(.img)，也可以打开真实设备(如 /dev/rdiskN，需要权限)。
    上层所有解析都建立在 read_sector / write_sector 之上，
    因此满足“自己解析磁盘块，而不是使用文件系统 API”的要求。
    """

    def __init__(self, path, sector_size=512, writable=False):
        self.path = path
        self.sector_size = sector_size
        self.writable = writable
        mode = "r+b" if writable else "rb"
        self.f = open(path, mode)

    def read_sector(self, lba, count=1):
        """读取从逻辑扇区号 lba 开始的 count 个扇区，返回 bytes。"""
        self.f.seek(lba * self.sector_size)
        return self.f.read(count * self.sector_size)

    def write_sector(self, lba, data):
        """把 data 写入扇区 lba（data 长度应为扇区大小的整数倍）。"""
        if not self.writable:
            raise PermissionError("设备以只读方式打开，无法写入")
        assert len(data) % self.sector_size == 0, "写入数据必须按扇区对齐"
        self.f.seek(lba * self.sector_size)
        self.f.write(data)
        self.f.flush()

    def read_bytes(self, offset, length):
        """按绝对字节偏移读取（用于读取引导扇区字段等）。"""
        self.f.seek(offset)
        return self.f.read(length)

    def close(self):
        self.f.close()


class BootSector:
    """
    引导扇区 / BPB(BIOS Parameter Block) 解析。

    这里描述了整个卷的 **物理布局**：扇区大小、每簇扇区数、FAT 位置与大小、
    数据区起点、根目录簇号等。所有偏移量都来自 FAT32 官方规范。
    """

    def __init__(self, raw):
        self.raw = raw
        # 跳转指令 / OEM 名（offset 3..10）
        self.oem_name          = raw[3:11].decode("ascii", "replace").strip()
        # --- BPB 通用字段 ---
        self.bytes_per_sector    = struct.unpack_from("<H", raw, 11)[0]
        self.sectors_per_cluster = raw[13]
        self.reserved_sectors    = struct.unpack_from("<H", raw, 14)[0]
        self.num_fats            = raw[16]
        self.root_entry_count    = struct.unpack_from("<H", raw, 17)[0]   # FAT32 = 0
        self.total_sectors_16    = struct.unpack_from("<H", raw, 19)[0]
        self.media               = raw[21]
        self.fat_size_16         = struct.unpack_from("<H", raw, 22)[0]   # FAT32 = 0
        self.sectors_per_track   = struct.unpack_from("<H", raw, 24)[0]
        self.num_heads           = struct.unpack_from("<H", raw, 26)[0]
        self.hidden_sectors      = struct.unpack_from("<I", raw, 28)[0]
        self.total_sectors_32    = struct.unpack_from("<I", raw, 32)[0]
        # --- FAT32 扩展 BPB 字段 ---
        self.fat_size_32         = struct.unpack_from("<I", raw, 36)[0]   # 每个 FAT 占扇区数
        self.ext_flags           = struct.unpack_from("<H", raw, 40)[0]
        self.fs_version          = struct.unpack_from("<H", raw, 42)[0]
        self.root_cluster        = struct.unpack_from("<I", raw, 44)[0]   # 根目录起始簇(一般=2)
        self.fs_info_sector      = struct.unpack_from("<H", raw, 48)[0]
        self.backup_boot_sector  = struct.unpack_from("<H", raw, 50)[0]
        self.volume_label        = raw[71:82].decode("ascii", "replace").strip()
        self.fs_type             = raw[82:90].decode("ascii", "replace").strip()
        self.signature           = struct.unpack_from("<H", raw, 510)[0]  # 应为 0xAA55

    @property
    def fat_size(self):
        return self.fat_size_32 if self.fat_size_32 else self.fat_size_16

    @property
    def total_sectors(self):
        return self.total_sectors_32 if self.total_sectors_32 else self.total_sectors_16

    def is_valid(self):
        return (self.signature == 0xAA55
                and self.bytes_per_sector in (512, 1024, 2048, 4096)
                and self.sectors_per_cluster > 0)


class DirEntry:
    """一个已解析的目录项（文件或子目录）。"""

    def __init__(self, name, attr, cluster, size, is_dir,
                 short_name="", entry_offset=None,
                 crt_time=None, wrt_time=None):
        self.name          = name          # 长文件名(或 8.3 名)
        self.short_name    = short_name    # 8.3 短名
        self.attr          = attr
        self.first_cluster = cluster
        self.size          = size
        self.is_dir        = is_dir
        self.entry_offset  = entry_offset  # (cluster, index) 便于写回/定位
        self.crt_time      = crt_time
        self.wrt_time      = wrt_time

    @property
    def is_directory(self):
        return self.is_dir

    def __repr__(self):
        kind = "DIR " if self.is_dir else "FILE"
        return f"<{kind} {self.name!r} clus={self.first_cluster} size={self.size}>"


class Fat32:
    """
    FAT32 卷的高层视图：在 BlockDevice 之上实现簇链、目录、读文件、写文件。
    """

    def __init__(self, device: BlockDevice):
        self.dev = device
        boot_raw = device.read_sector(0)
        self.boot = BootSector(boot_raw)
        if not self.boot.is_valid():
            raise ValueError("不是有效的 FAT32 引导扇区(签名或 BPB 字段异常)")

        b = self.boot
        # 让底层块设备使用真正的扇区大小
        self.dev.sector_size = b.bytes_per_sector

        # ---- 物理布局关键计算 ----
        self.fat_start_sector   = b.reserved_sectors
        self.data_start_sector  = b.reserved_sectors + b.num_fats * b.fat_size
        self.cluster_size       = b.sectors_per_cluster * b.bytes_per_sector
        data_sectors            = b.total_sectors - self.data_start_sector
        total_by_data           = data_sectors // b.sectors_per_cluster
        # FAT 表本身能寻址的簇数有限（每项 4 字节），取两者较小值
        fat_capacity            = (b.fat_size * b.bytes_per_sector) // 4 - 2
        self.total_clusters     = min(total_by_data, fat_capacity)
        # 有效簇号范围 [2, total_clusters+1]
        self.max_cluster        = self.total_clusters + 1

        # FAT 表缓存（整表读入内存，加速空闲位图/簇链遍历）
        self._fat_cache = None

    # ------------------------------------------------------------------ #
    # 簇 <-> 扇区 换算
    # ------------------------------------------------------------------ #
    def cluster_to_sector(self, cluster):
        """簇号 -> 该簇第一个扇区的 LBA。数据区从簇 2 开始。"""
        return self.data_start_sector + (cluster - 2) * self.boot.sectors_per_cluster

    def read_cluster(self, cluster):
        """读出一整个簇的数据。"""
        lba = self.cluster_to_sector(cluster)
        return self.dev.read_sector(lba, self.boot.sectors_per_cluster)

    def write_cluster(self, cluster, data):
        """写入一整个簇（不足补零，超出截断到簇大小）。"""
        if len(data) < self.cluster_size:
            data = data + b"\x00" * (self.cluster_size - len(data))
        elif len(data) > self.cluster_size:
            data = data[:self.cluster_size]
        lba = self.cluster_to_sector(cluster)
        self.dev.write_sector(lba, data)

    # ------------------------------------------------------------------ #
    # FAT 表读写
    # ------------------------------------------------------------------ #
    def _load_fat(self):
        """把第一个 FAT 表整体读进内存缓存。"""
        if self._fat_cache is None:
            self._fat_cache = bytearray(
                self.dev.read_sector(self.fat_start_sector, self.boot.fat_size))
        return self._fat_cache

    def read_fat_entry(self, cluster):
        """读取 FAT 表项：返回该簇指向的下一个簇号（或 EOC/FREE/BAD）。"""
        fat = self._load_fat()
        off = cluster * 4
        val = struct.unpack_from("<I", fat, off)[0]
        return val & FAT_MASK

    def write_fat_entry(self, cluster, value):
        """
        写 FAT 表项（同时写入所有 FAT 副本，保持一致）。
        只修改低 28 位，高 4 位保留。
        """
        fat = self._load_fat()
        off = cluster * 4
        old = struct.unpack_from("<I", fat, off)[0]
        new = (old & 0xF0000000) | (value & FAT_MASK)
        struct.pack_into("<I", fat, off, new)

        # 计算该表项所在扇区，写回每一个 FAT 副本，只写这一个扇区（高效）
        b = self.boot
        sector_in_fat = off // b.bytes_per_sector
        sector_off    = (off // b.bytes_per_sector) * b.bytes_per_sector
        sector_data   = bytes(fat[sector_off:sector_off + b.bytes_per_sector])
        for i in range(b.num_fats):
            lba = self.fat_start_sector + i * b.fat_size + sector_in_fat
            self.dev.write_sector(lba, sector_data)

    def get_cluster_chain(self, start_cluster):
        """
        跟随 FAT 表得到某文件/目录占用的完整簇链。
        这是“显示某个文件分配的磁盘块”的核心。
        """
        chain = []
        cluster = start_cluster
        if cluster < 2:
            return chain
        visited = set()
        while 2 <= cluster <= self.max_cluster and cluster < FAT_BAD:
            if cluster in visited:            # 防御环状损坏
                break
            visited.add(cluster)
            chain.append(cluster)
            nxt = self.read_fat_entry(cluster)
            if nxt >= FAT_EOC or nxt == FAT_FREE or nxt == FAT_BAD:
                break
            cluster = nxt
        return chain

    def fat_status_map(self):
        """
        返回整张 FAT 的占用位图：list，索引 = 簇号，值为
            'free' / 'used' / 'eoc' / 'bad' / 'reserved'
        供 GUI 绘制“磁盘块空闲状态”。
        """
        status = []
        for c in range(self.max_cluster + 1):
            if c < 2:
                status.append("reserved")
                continue
            v = self.read_fat_entry(c)
            if v == FAT_FREE:
                status.append("free")
            elif v == FAT_BAD:
                status.append("bad")
            elif v >= FAT_EOC:
                status.append("eoc")     # 已用且是簇链末尾
            else:
                status.append("used")
        return status

    def count_free_clusters(self):
        free = 0
        for c in range(2, self.max_cluster + 1):
            if self.read_fat_entry(c) == FAT_FREE:
                free += 1
        return free

    def find_free_cluster(self, after=2):
        """找到第一个空闲簇（用于分配）。"""
        for c in range(max(2, after), self.max_cluster + 1):
            if self.read_fat_entry(c) == FAT_FREE:
                return c
        raise RuntimeError("磁盘已满，没有空闲簇")

    # ------------------------------------------------------------------ #
    # 目录解析（含长文件名 LFN）
    # ------------------------------------------------------------------ #
    def _iter_dir_raw(self, start_cluster):
        """
        逐 32 字节产出目录中的原始项 (raw32, cluster, index_in_cluster)。
        遇到 0x00 起始字节表示目录结束。
        """
        entries_per_cluster = self.cluster_size // 32
        for cluster in self.get_cluster_chain(start_cluster):
            data = self.read_cluster(cluster)
            for i in range(entries_per_cluster):
                raw = data[i * 32:(i + 1) * 32]
                if raw[0] == 0x00:           # 目录结束标志
                    return
                yield raw, cluster, i

    @staticmethod
    def _decode_short_name(raw):
        """解析 8.3 短文件名。"""
        name = raw[0:8].decode("ascii", "replace").rstrip()
        ext  = raw[8:11].decode("ascii", "replace").rstrip()
        # 0x05 是对首字节 0xE5 的转义
        if raw[0] == 0x05:
            name = "\xe5" + name[1:]
        if ext:
            return f"{name}.{ext}"
        return name

    def list_dir(self, start_cluster):
        """
        解析一个目录，返回 DirEntry 列表。
        自动组合长文件名(LFN)项和其后的 8.3 短目录项。
        """
        result = []
        lfn_parts = []          # 收集 LFN 片段

        for raw, cluster, idx in self._iter_dir_raw(start_cluster):
            first = raw[0]
            attr  = raw[11]

            if first == 0xE5:                 # 已删除项，跳过并清空 LFN
                lfn_parts = []
                continue

            if attr == ATTR_LONG_NAME:        # 长文件名项
                seq = raw[0] & 0x1F
                chars = raw[1:11] + raw[14:26] + raw[28:32]
                # 每 2 字节一个 UTF-16LE 字符
                text = chars.decode("utf-16-le", "replace")
                # 去掉 0x0000 / 0xFFFF 填充
                text = text.split("\x00")[0].replace("￿", "")
                lfn_parts.append((seq, text))
                continue

            # 到这里是普通 8.3 目录项
            short = self._decode_short_name(raw)
            if lfn_parts:
                lfn_parts.sort(key=lambda x: x[0])
                long_name = "".join(t for _, t in lfn_parts)
                name = long_name
            else:
                name = short
            lfn_parts = []

            # 卷标项跳过（不是文件也不是目录）
            if attr & ATTR_VOLUME_ID and not (attr & ATTR_DIRECTORY):
                continue

            hi = struct.unpack_from("<H", raw, 20)[0]
            lo = struct.unpack_from("<H", raw, 26)[0]
            cluster_no = (hi << 16) | lo
            size = struct.unpack_from("<I", raw, 28)[0]
            is_dir = bool(attr & ATTR_DIRECTORY)

            crt = self._decode_datetime(raw, 14, 16)
            wrt = self._decode_datetime(raw, 22, 24)

            result.append(DirEntry(
                name=name, attr=attr, cluster=cluster_no, size=size,
                is_dir=is_dir, short_name=short,
                entry_offset=(cluster, idx), crt_time=crt, wrt_time=wrt))
        return result

    @staticmethod
    def _decode_datetime(raw, time_off, date_off):
        """把 FAT 的日期/时间字段解析成字符串。"""
        t = struct.unpack_from("<H", raw, time_off)[0]
        d = struct.unpack_from("<H", raw, date_off)[0]
        if d == 0:
            return ""
        year  = ((d >> 9) & 0x7F) + 1980
        month = (d >> 5) & 0x0F
        day   = d & 0x1F
        hour  = (t >> 11) & 0x1F
        minute = (t >> 5) & 0x3F
        sec   = (t & 0x1F) * 2
        return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{sec:02d}"

    # ------------------------------------------------------------------ #
    # 读文件内容
    # ------------------------------------------------------------------ #
    def read_file(self, entry: DirEntry):
        """按簇链读出文件全部内容，截断到真实文件大小。"""
        data = bytearray()
        for cluster in self.get_cluster_chain(entry.first_cluster):
            data += self.read_cluster(cluster)
        return bytes(data[:entry.size])

    def resolve_path(self, path):
        """
        把形如 '/DIR/SUB/FILE.TXT' 的路径解析成 DirEntry。
        根目录返回 None（用 root_cluster 表示）。
        """
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        cluster = self.boot.root_cluster
        entry = None
        for part in parts:
            found = None
            for e in self.list_dir(cluster):
                if e.name.upper() == part.upper():
                    found = e
                    break
            if found is None:
                raise FileNotFoundError(f"路径不存在: {path} (在 {part} 处)")
            entry = found
            cluster = found.first_cluster
        return entry

    # ================================================================== #
    #  写入：直接改写 FAT + 目录项 + 数据簇 来创建文件
    # ================================================================== #
    def _alloc_cluster_chain(self, n):
        """分配 n 个簇并把它们在 FAT 中串成链，返回簇号列表。"""
        clusters = []
        prev = None
        search_from = 2
        for _ in range(n):
            c = self.find_free_cluster(search_from)
            search_from = c + 1
            # 先占位为 EOC，避免下一次 find_free 又找到它
            self.write_fat_entry(c, FAT_EOC)
            if prev is not None:
                self.write_fat_entry(prev, c)   # 把前一个簇指向当前簇
            clusters.append(c)
            prev = c
        return clusters

    @staticmethod
    def _make_short_name(name, existing_upper):
        """
        为写入生成一个 8.3 短名（不含点，name8+ext3 各右侧空格补齐）。
        若冲突则采用 ~1、~2 数字尾缀。
        返回 11 字节的原始短名域。
        """
        name = name.upper()
        if "." in name:
            base, ext = name.rsplit(".", 1)
        else:
            base, ext = name, ""
        # 过滤非法字符
        keep = lambda s: "".join(ch for ch in s if ch.isalnum() or ch in "_~")
        base = keep(base) or "FILE"
        ext = keep(ext)[:3]

        def build(b):
            return (b[:8].ljust(8) + ext.ljust(3))[:11]

        if len(base) <= 8 and build(base) not in existing_upper:
            return build(base).encode("ascii", "replace")

        # 需要 ~n 数字尾
        for n in range(1, 100):
            suffix = f"~{n}"
            b = (base[:8 - len(suffix)] + suffix)
            cand = build(b)
            if cand not in existing_upper:
                return cand.encode("ascii", "replace")
        raise RuntimeError("无法生成唯一短文件名")

    @staticmethod
    def _lfn_checksum(short11):
        """LFN 校验和算法（针对 11 字节短名）。"""
        s = 0
        for ch in short11:
            s = (((s & 1) << 7) + (s >> 1) + ch) & 0xFF
        return s

    def _build_dir_entries(self, long_name, short11, attr,
                           first_cluster, size):
        """
        构造需要写入目录的全部 32 字节项：
        若名字超过 8.3，就生成若干 LFN 项 + 1 个短目录项。
        返回 bytes（长度为 32 的倍数）。
        """
        entries = b""
        need_lfn = (long_name != self._decode_short_name(short11 + b"\x00" * 21)
                    or len(long_name) > 12 or any(ord(c) > 127 for c in long_name))

        if need_lfn:
            checksum = self._lfn_checksum(short11)
            # 每个 LFN 项存 13 个 UTF-16 字符
            utf16 = long_name.encode("utf-16-le")
            chars = [utf16[i:i + 2] for i in range(0, len(utf16), 2)]
            chars.append(b"\x00\x00")                    # 结尾 NUL
            while len(chars) % 13 != 0:
                chars.append(b"\xff\xff")                # 0xFFFF 填充
            total = len(chars) // 13
            for i in range(total):
                seq = total - i                          # 逆序，最后一片先写
                group = chars[(total - 1 - i) * 13:(total - i) * 13]
                order = seq | (0x40 if i == 0 else 0x00) # 首个(物理最后)加 0x40
                e = bytearray(32)
                e[0]  = order
                e[11] = ATTR_LONG_NAME
                e[12] = 0
                e[13] = checksum
                blob = b"".join(group)
                e[1:11]  = blob[0:10]
                e[14:26] = blob[10:22]
                e[28:32] = blob[22:26]
                entries += bytes(e)

        # 短目录项
        e = bytearray(32)
        e[0:11] = short11
        e[11] = attr
        struct.pack_into("<H", e, 20, (first_cluster >> 16) & 0xFFFF)
        struct.pack_into("<H", e, 26, first_cluster & 0xFFFF)
        struct.pack_into("<I", e, 28, size)
        # 简单填个固定日期(2024-01-01)
        date = ((2024 - 1980) << 9) | (1 << 5) | 1
        struct.pack_into("<H", e, 16, date)   # 创建日期
        struct.pack_into("<H", e, 24, date)   # 修改日期
        entries += bytes(e)
        return entries

    def _find_dir_slots(self, dir_cluster, count):
        """
        在目录中找连续 count 个空闲(0x00 或 0xE5)目录项槽位，
        必要时给目录扩簇。返回列表 [(cluster, index), ...]。
        """
        entries_per_cluster = self.cluster_size // 32
        chain = self.get_cluster_chain(dir_cluster)
        free_run = []
        for cluster in chain:
            data = self.read_cluster(cluster)
            for i in range(entries_per_cluster):
                b0 = data[i * 32]
                if b0 == 0x00 or b0 == 0xE5:
                    free_run.append((cluster, i))
                    if len(free_run) == count:
                        return free_run
                else:
                    free_run = []
        # 目录空间不够 -> 给目录再分配一个簇
        new_c = self.find_free_cluster()
        self.write_fat_entry(new_c, FAT_EOC)
        self.write_fat_entry(chain[-1], new_c)
        self.write_cluster(new_c, b"\x00" * self.cluster_size)  # 清零
        self._fat_cache = None   # 失效缓存（下次重新读）
        # 递归再找
        return self._find_dir_slots(dir_cluster, count)

    def create_file(self, dir_cluster, filename, content: bytes):
        """
        在 dir_cluster 指向的目录中，直接写盘创建一个文件。

        步骤（全部手动改写磁盘块）：
          1. 计算需要多少簇，分配并串成 FAT 簇链
          2. 把 content 写入这些数据簇
          3. 生成短名(必要时含 LFN)目录项，写入父目录的空闲槽
          4. FAT 副本已在 write_fat_entry 中同步更新

        返回新建文件的起始簇号。
        """
        if not self.dev.writable:
            raise PermissionError("卷以只读方式打开，无法创建文件")

        # 1) 分配簇链
        n_clusters = max(1, (len(content) + self.cluster_size - 1) // self.cluster_size)
        clusters = self._alloc_cluster_chain(n_clusters)

        # 2) 写数据簇
        for i, c in enumerate(clusters):
            chunk = content[i * self.cluster_size:(i + 1) * self.cluster_size]
            self.write_cluster(c, chunk)

        # 3) 生成并写入目录项
        existing = {e.short_name.replace(".", "").ljust(11).upper()[:11]
                    for e in self.list_dir(dir_cluster)}
        short11 = self._make_short_name(filename, existing)
        raw_entries = self._build_dir_entries(
            filename, short11, ATTR_ARCHIVE, clusters[0], len(content))
        n_slots = len(raw_entries) // 32
        slots = self._find_dir_slots(dir_cluster, n_slots)

        entries_per_cluster = self.cluster_size // 32
        # 逐槽写回（按簇聚合写，减少 I/O）
        by_cluster = {}
        for k, (cl, idx) in enumerate(slots):
            by_cluster.setdefault(cl, {})[idx] = raw_entries[k * 32:(k + 1) * 32]
        for cl, idx_map in by_cluster.items():
            data = bytearray(self.read_cluster(cl))
            for idx, blob in idx_map.items():
                data[idx * 32:(idx + 1) * 32] = blob
            self.write_cluster(cl, bytes(data))

        self._fat_cache = None      # 让位图/簇链下次重新读取真实盘面
        return clusters[0]

    def create_dir(self, parent_cluster, dirname):
        """
        直接写盘创建一个子目录：
          1. 分配 1 个簇作为新目录的数据区
          2. 在其中写入 "." 和 ".." 两个特殊目录项
          3. 在父目录里加入指向该目录的目录项(属性含 DIRECTORY)
        返回新目录的起始簇号。
        """
        if not self.dev.writable:
            raise PermissionError("卷以只读方式打开，无法创建目录")

        # 1) 给新目录分配一个簇并清零
        new_c = self.find_free_cluster()
        self.write_fat_entry(new_c, FAT_EOC)
        self.write_cluster(new_c, b"\x00" * self.cluster_size)

        # 2) 写 "." 和 ".." 目录项
        dot = bytearray(32)
        dot[0:11] = b".          "
        dot[11] = ATTR_DIRECTORY
        struct.pack_into("<H", dot, 20, (new_c >> 16) & 0xFFFF)
        struct.pack_into("<H", dot, 26, new_c & 0xFFFF)
        dotdot = bytearray(32)
        dotdot[0:11] = b"..         "
        dotdot[11] = ATTR_DIRECTORY
        # 根目录的 ".." 指向簇 0（规范约定）
        pc = 0 if parent_cluster == self.boot.root_cluster else parent_cluster
        struct.pack_into("<H", dotdot, 20, (pc >> 16) & 0xFFFF)
        struct.pack_into("<H", dotdot, 26, pc & 0xFFFF)
        block = bytearray(self.cluster_size)
        block[0:32] = dot
        block[32:64] = dotdot
        self.write_cluster(new_c, bytes(block))

        # 3) 在父目录添加目录项
        existing = {e.short_name.replace(".", "").ljust(11).upper()[:11]
                    for e in self.list_dir(parent_cluster)}
        short11 = self._make_short_name(dirname, existing)
        raw_entries = self._build_dir_entries(
            dirname, short11, ATTR_DIRECTORY, new_c, 0)   # 目录 size=0
        n_slots = len(raw_entries) // 32
        slots = self._find_dir_slots(parent_cluster, n_slots)
        by_cluster = {}
        for k, (cl, idx) in enumerate(slots):
            by_cluster.setdefault(cl, {})[idx] = raw_entries[k * 32:(k + 1) * 32]
        for cl, idx_map in by_cluster.items():
            data = bytearray(self.read_cluster(cl))
            for idx, blob in idx_map.items():
                data[idx * 32:(idx + 1) * 32] = blob
            self.write_cluster(cl, bytes(data))

        self._fat_cache = None
        return new_c

    # ------------------------------------------------------------------ #
    # 概要信息
    # ------------------------------------------------------------------ #
    def summary(self):
        b = self.boot
        return {
            "OEM 名":          b.oem_name,
            "卷标":            b.volume_label,
            "文件系统类型":     b.fs_type,
            "每扇区字节数":     b.bytes_per_sector,
            "每簇扇区数":       b.sectors_per_cluster,
            "簇大小(字节)":     self.cluster_size,
            "保留扇区数":       b.reserved_sectors,
            "FAT 个数":        b.num_fats,
            "每个FAT扇区数":    b.fat_size,
            "总扇区数":         b.total_sectors,
            "FAT起始扇区":      self.fat_start_sector,
            "数据区起始扇区":   self.data_start_sector,
            "根目录起始簇":     b.root_cluster,
            "总簇数":          self.total_clusters,
            "FSInfo扇区":      b.fs_info_sector,
        }

    def close(self):
        self.dev.close()


# ---------------------------------------------------------------------------
# 便捷打开函数
# ---------------------------------------------------------------------------
def open_volume(path, writable=False):
    dev = BlockDevice(path, writable=writable)
    return Fat32(dev)


if __name__ == "__main__":
    # 简单命令行自检： python fat32.py <镜像路径>
    import sys
    if len(sys.argv) < 2:
        print("用法: python fat32.py <fat32镜像或设备>")
        sys.exit(1)
    fs = open_volume(sys.argv[1])
    print("=== 卷信息 ===")
    for k, v in fs.summary().items():
        print(f"  {k:14s}: {v}")
    print("\n=== 根目录 ===")
    for e in fs.list_dir(fs.boot.root_cluster):
        chain = fs.get_cluster_chain(e.first_cluster)
        print(f"  {e.name:24s} {'<DIR>' if e.is_dir else e.size:>10} "
              f"clus={e.first_cluster} chain_len={len(chain)}")
    print(f"\n空闲簇数: {fs.count_free_clusters()} / {fs.total_clusters}")
    fs.close()
