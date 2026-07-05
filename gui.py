"""
gui.py  ——  基于 FAT32 的文件浏览器（图形界面）
==================================================

依赖: 标准库 tkinter（无需第三方包）
依赖: 同目录 fat32.py（自己解析磁盘块的核心库）

功能对应课程设计要求:
  * 要求4 —— 解析并显示 U 盘/镜像上的目录和文件（左侧目录树 + 文件列表）
  * 要求5 —— 图形化展示磁盘块(簇)的空闲状态位图；
             选中某文件时高亮它所占用的磁盘块；显示簇链信息
  * 要求6 —— 通过“新建文件”按钮，直接写文件系统磁盘块创建文件

用法:
    python gui.py [镜像或设备路径]
    不带参数则启动后用“打开镜像”按钮选择。
"""

import os
import sys
import math
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fat32


# 磁盘块位图配色
COLORS = {
    "free":     "#e8f5e9",   # 空闲 - 浅绿
    "used":     "#42a5f5",   # 已用 - 蓝
    "eoc":      "#1e88e5",   # 已用(簇链末尾) - 深蓝
    "bad":      "#e53935",   # 坏簇 - 红
    "reserved": "#9e9e9e",   # 保留(簇0/1) - 灰
    "highlight":"#ff9800",   # 当前文件占用 - 橙(高亮)
    "grid":     "#cfd8dc",
}


class Fat32BrowserGUI:
    def __init__(self, root, image_path=None):
        self.root = root
        self.root.title("基于 FAT32 的文件浏览器 —— 操作系统课程设计")
        self.root.geometry("1180x720")

        self.fs = None
        self.status_map = []            # 每个簇的状态
        self.highlight_clusters = set() # 当前选中文件占用的簇
        self.cell = 8                   # 位图单元像素
        self.cols = 128                 # 每行多少个簇
        # 大盘时把多个簇聚合到一个格子，避免几十万个矩形
        self.group = 1

        self._build_ui()

        if image_path and os.path.exists(image_path):
            self._open_path(image_path, writable=True)

    # ------------------------------------------------------------------ #
    # 界面布局
    # ------------------------------------------------------------------ #
    def _build_ui(self):
        # 顶部工具条
        toolbar = tk.Frame(self.root, bd=1, relief=tk.RAISED)
        toolbar.pack(side=tk.TOP, fill=tk.X)
        tk.Button(toolbar, text="打开镜像/设备", command=self.on_open).pack(side=tk.LEFT, padx=3, pady=3)
        tk.Button(toolbar, text="刷新", command=self.refresh).pack(side=tk.LEFT, padx=3)
        tk.Button(toolbar, text="新建文件(写盘)", command=self.on_create_file).pack(side=tk.LEFT, padx=3)
        tk.Button(toolbar, text="新建文件夹(写盘)", command=self.on_create_dir).pack(side=tk.LEFT, padx=3)
        tk.Button(toolbar, text="查看文件内容", command=self.on_view_file).pack(side=tk.LEFT, padx=3)
        self.info_label = tk.Label(toolbar, text="未打开卷", anchor="w")
        self.info_label.pack(side=tk.LEFT, padx=15)

        # 主分割：左(目录树) | 右(位图 + 详情)
        main = tk.PanedWindow(self.root, orient=tk.HORIZONTAL, sashwidth=5)
        main.pack(fill=tk.BOTH, expand=True)

        # ---- 左：目录树 + 文件列表 ----
        left = tk.Frame(main)
        main.add(left, width=430)

        tk.Label(left, text="目录 / 文件", bg="#eceff1", anchor="w").pack(fill=tk.X)
        self.tree = ttk.Treeview(left, columns=("size", "cluster", "type"), show="tree headings")
        self.tree.heading("#0", text="名称")
        self.tree.heading("size", text="大小")
        self.tree.heading("cluster", text="起始簇")
        self.tree.heading("type", text="类型")
        self.tree.column("#0", width=200)
        self.tree.column("size", width=80, anchor="e")
        self.tree.column("cluster", width=70, anchor="e")
        self.tree.column("type", width=50, anchor="center")
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_select_entry)
        self.tree.bind("<<TreeviewOpen>>", self.on_expand)

        # ---- 右：上=位图，下=详情 ----
        right = tk.PanedWindow(main, orient=tk.VERTICAL, sashwidth=5)
        main.add(right)

        # 位图区
        map_frame = tk.Frame(right)
        right.add(map_frame, height=460)
        hdr = tk.Frame(map_frame)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="磁盘块(簇)分配状态位图", bg="#eceff1", anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._build_legend(hdr)

        cwrap = tk.Frame(map_frame)
        cwrap.pack(fill=tk.BOTH, expand=True)
        self.canvas = tk.Canvas(cwrap, bg="white", highlightthickness=0)
        cvsb = ttk.Scrollbar(cwrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=cvsb.set)
        cvsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.canvas.bind("<Motion>", self.on_canvas_hover)

        # 详情区
        detail_frame = tk.Frame(right)
        right.add(detail_frame)
        tk.Label(detail_frame, text="详情 / 簇链信息", bg="#eceff1", anchor="w").pack(fill=tk.X)
        self.detail = tk.Text(detail_frame, height=10, wrap="word", font=("Menlo", 11))
        dsb = ttk.Scrollbar(detail_frame, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=dsb.set)
        dsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.detail.pack(fill=tk.BOTH, expand=True)

    def _build_legend(self, parent):
        legend = tk.Frame(parent)
        legend.pack(side=tk.RIGHT, padx=6)
        for label, key in [("空闲", "free"), ("已用", "used"),
                           ("末尾", "eoc"), ("当前文件", "highlight"),
                           ("保留", "reserved")]:
            tk.Label(legend, text="■", fg=COLORS[key]).pack(side=tk.LEFT)
            tk.Label(legend, text=label).pack(side=tk.LEFT, padx=(0, 6))

    # ------------------------------------------------------------------ #
    # 打开卷
    # ------------------------------------------------------------------ #
    def on_open(self):
        path = filedialog.askopenfilename(
            title="选择 FAT32 镜像或设备",
            filetypes=[("磁盘镜像", "*.img *.dd *.raw"), ("所有文件", "*.*")])
        if path:
            self._open_path(path, writable=True)

    def _open_path(self, path, writable=True):
        try:
            if self.fs:
                self.fs.close()
            # 尝试可写打开，失败则只读
            try:
                self.fs = fat32.open_volume(path, writable=writable)
            except PermissionError:
                self.fs = fat32.open_volume(path, writable=False)
                messagebox.showwarning("只读", "无写权限，已以只读方式打开。")
            self.image_path = path
        except Exception as e:
            messagebox.showerror("打开失败", str(e))
            return
        self._decide_grouping()
        self.refresh()

    def _decide_grouping(self):
        """簇太多时聚合，控制矩形数量在几万个以内。"""
        n = self.fs.total_clusters
        self.group = max(1, math.ceil(n / 40000))

    # ------------------------------------------------------------------ #
    # 刷新：卷信息 + 目录树 + 位图
    # ------------------------------------------------------------------ #
    def refresh(self):
        if not self.fs:
            return
        s = self.fs.summary()
        free = self.fs.count_free_clusters()
        self.info_label.config(
            text=f"卷: {os.path.basename(self.image_path)}  |  "
                 f"簇大小 {s['簇大小(字节)']}B  |  总簇 {s['总簇数']}  |  "
                 f"空闲 {free}  |  已用 {s['总簇数']-free}")
        self.status_map = self.fs.fat_status_map()
        self._populate_tree()
        self._draw_bitmap()
        self._show_volume_detail()

    def _populate_tree(self):
        self.tree.delete(*self.tree.get_children())
        root_cluster = self.fs.boot.root_cluster
        root_id = self.tree.insert("", "end", text="/ (根目录)",
                                   values=("", root_cluster, "DIR"),
                                   open=True)
        self.tree.item(root_id, tags=("dir",))
        self._node_cluster = {root_id: root_cluster}
        self._fill_children(root_id, root_cluster)

    def _fill_children(self, parent_id, cluster):
        for e in self.fs.list_dir(cluster):
            if e.name in (".", ".."):
                continue
            if e.is_dir:
                node = self.tree.insert(parent_id, "end", text="📁 " + e.name,
                                        values=("<DIR>", e.first_cluster, "DIR"))
                self._node_cluster[node] = e.first_cluster
                # 放一个占位子节点，展开时再真正加载（懒加载）
                self.tree.insert(node, "end", text="...")
            else:
                node = self.tree.insert(parent_id, "end", text="📄 " + e.name,
                                        values=(e.size, e.first_cluster, "FILE"))
                self._node_cluster[node] = e.first_cluster
                self._node_entry = getattr(self, "_node_entry", {})
                self._node_entry[node] = e

    def on_expand(self, event):
        node = self.tree.focus()
        children = self.tree.get_children(node)
        # 若第一个子节点是占位符 "..."，就真正加载
        if len(children) == 1 and self.tree.item(children[0], "text") == "...":
            self.tree.delete(children[0])
            cluster = self._node_cluster.get(node)
            if cluster:
                self._fill_children(node, cluster)

    # ------------------------------------------------------------------ #
    # 目录项选择 -> 高亮它占用的簇
    # ------------------------------------------------------------------ #
    def on_select_entry(self, event):
        node = self.tree.focus()
        vals = self.tree.item(node, "values")
        if not vals:
            return
        cluster = self._node_cluster.get(node)
        typ = vals[2] if len(vals) > 2 else ""
        if cluster and cluster >= 2:
            chain = self.fs.get_cluster_chain(cluster)
            self.highlight_clusters = set(chain)
            self._draw_highlight()
            self._show_entry_detail(node, cluster, chain, typ)
        else:
            self.highlight_clusters = set()
            self._draw_bitmap()

    def _show_entry_detail(self, node, cluster, chain, typ):
        name = self.tree.item(node, "text")
        self.detail.delete("1.0", tk.END)
        lines = [f"名称: {name}", f"类型: {typ}", f"起始簇: {cluster}",
                 f"占用簇数: {len(chain)}",
                 f"占用磁盘空间: {len(chain)*self.fs.cluster_size} 字节"]
        # 簇链展示（每个簇对应的扇区）
        lines.append("")
        lines.append("簇链 (cluster -> LBA 扇区):")
        preview = chain[:60]
        for c in preview:
            lba = self.fs.cluster_to_sector(c)
            lines.append(f"  簇 {c:>7}  ->  扇区 {lba}")
        if len(chain) > len(preview):
            lines.append(f"  ... 共 {len(chain)} 个簇（省略其余）")
        self.detail.insert("1.0", "\n".join(lines))

    def _show_volume_detail(self):
        self.detail.delete("1.0", tk.END)
        lines = ["=== FAT32 卷物理布局 ==="]
        for k, v in self.fs.summary().items():
            lines.append(f"  {k:14s}: {v}")
        self.detail.insert("1.0", "\n".join(lines))

    # ------------------------------------------------------------------ #
    # 位图绘制
    # ------------------------------------------------------------------ #
    def _cell_count(self):
        return math.ceil(len(self.status_map) / self.group)

    def _draw_bitmap(self):
        self.canvas.delete("all")
        if not self.status_map:
            return
        n_cells = self._cell_count()
        rows = math.ceil(n_cells / self.cols)
        cell = self.cell
        self._cell_rects = {}   # cell_index -> canvas item

        for ci in range(n_cells):
            # 聚合该格覆盖的簇，取“最重”的状态显示
            start = ci * self.group
            end = min(start + self.group, len(self.status_map))
            state = self._aggregate_state(start, end)
            r, c = divmod(ci, self.cols)
            x0, y0 = c * cell, r * cell
            rect = self.canvas.create_rectangle(
                x0, y0, x0 + cell - 1, y0 + cell - 1,
                fill=COLORS[state], outline=COLORS["grid"], width=0)
            self._cell_rects[ci] = rect

        self.canvas.config(scrollregion=(0, 0, self.cols * cell, rows * cell))
        if self.highlight_clusters:
            self._draw_highlight()

    def _aggregate_state(self, start, end):
        seg = self.status_map[start:end]
        if "bad" in seg:
            return "bad"
        if any(s in ("used", "eoc") for s in seg):
            return "eoc" if all(s in ("used", "eoc", "reserved") for s in seg) and "used" not in seg else "used"
        if all(s == "reserved" for s in seg):
            return "reserved"
        return "free"

    def _draw_highlight(self):
        """把当前文件占用的簇重新着色为高亮，其余恢复原色。"""
        if not hasattr(self, "_cell_rects"):
            return
        # 先整体重画基色（简单可靠）
        for ci, rect in self._cell_rects.items():
            start = ci * self.group
            end = min(start + self.group, len(self.status_map))
            hit = any((start <= cl < end) for cl in self.highlight_clusters) \
                  if self.group > 1 else (ci in self.highlight_clusters)
            if hit:
                self.canvas.itemconfig(rect, fill=COLORS["highlight"])
            else:
                state = self._aggregate_state(start, end)
                self.canvas.itemconfig(rect, fill=COLORS[state])

    def on_canvas_hover(self, event):
        if not self.status_map:
            return
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        c = int(x // self.cell)
        r = int(y // self.cell)
        if c < 0 or c >= self.cols:
            return
        ci = r * self.cols + c
        if ci >= self._cell_count():
            return
        start = ci * self.group
        end = min(start + self.group, len(self.status_map))
        if self.group == 1:
            state = self.status_map[start]
            self.canvas.itemconfig("tip", state="hidden")
            self.root.title(f"簇 {start}: {state}"
                            + ("  [当前文件]" if start in self.highlight_clusters else ""))
        else:
            self.root.title(f"格 {ci}: 簇 {start}~{end-1} (聚合 {self.group} 簇/格)")

    # ------------------------------------------------------------------ #
    # 要求6：直接写盘新建文件
    # ------------------------------------------------------------------ #
    def on_create_file(self):
        if not self.fs:
            messagebox.showinfo("提示", "请先打开一个卷。")
            return
        if not self.fs.dev.writable:
            messagebox.showwarning("只读", "当前卷只读，无法创建文件。")
            return
        # 目标目录：当前选中的目录，否则根目录
        cluster = self._target_dir_cluster()

        name = simpledialog.askstring("新建文件", "文件名 (可含中文/长名):",
                                      initialvalue="新建文件.txt")
        if not name:
            return
        content = simpledialog.askstring("新建文件",
                                         f"输入 '{name}' 的文本内容:",
                                         initialvalue="Hello, 这是通过直接写磁盘块创建的文件。")
        if content is None:
            return
        try:
            start = self.fs.create_file(cluster, name, content.encode("utf-8"))
            messagebox.showinfo("成功",
                f"已通过直接写磁盘块创建文件:\n{name}\n起始簇: {start}")
            self.refresh()
        except Exception as e:
            messagebox.showerror("创建失败", str(e))

    def _target_dir_cluster(self):
        """返回当前操作应写入的目录簇：选中目录则用它，否则根目录。"""
        node = self.tree.focus()
        vals = self.tree.item(node, "values")
        if vals and len(vals) > 2 and vals[2] == "DIR":
            return self._node_cluster.get(node, self.fs.boot.root_cluster)
        return self.fs.boot.root_cluster

    def on_create_dir(self):
        if not self.fs:
            messagebox.showinfo("提示", "请先打开一个卷。")
            return
        if not self.fs.dev.writable:
            messagebox.showwarning("只读", "当前卷只读，无法创建目录。")
            return
        cluster = self._target_dir_cluster()
        name = simpledialog.askstring("新建文件夹", "目录名 (可含中文/长名):",
                                      initialvalue="新建文件夹")
        if not name:
            return
        try:
            start = self.fs.create_dir(cluster, name)
            messagebox.showinfo("成功",
                f"已通过直接写磁盘块创建目录:\n{name}\n起始簇: {start}")
            self.refresh()
        except Exception as e:
            messagebox.showerror("创建失败", str(e))

    def on_view_file(self):
        node = self.tree.focus()
        vals = self.tree.item(node, "values")
        if not vals or len(vals) < 3 or vals[2] != "FILE":
            messagebox.showinfo("提示", "请先在左侧选中一个文件。")
            return
        entry = getattr(self, "_node_entry", {}).get(node)
        if not entry:
            return
        try:
            data = self.fs.read_file(entry)
        except Exception as e:
            messagebox.showerror("读取失败", str(e))
            return
        win = tk.Toplevel(self.root)
        win.title("文件内容: " + entry.name)
        win.geometry("640x480")
        txt = tk.Text(win, wrap="none", font=("Menlo", 11))
        txt.pack(fill=tk.BOTH, expand=True)
        try:
            txt.insert("1.0", data.decode("utf-8"))
        except UnicodeDecodeError:
            # 二进制 -> 十六进制预览
            hexlines = []
            for i in range(0, min(len(data), 4096), 16):
                chunk = data[i:i+16]
                hexs = " ".join(f"{b:02x}" for b in chunk)
                asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
                hexlines.append(f"{i:08x}  {hexs:<48}  {asc}")
            txt.insert("1.0", "\n".join(hexlines))


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else None
    root = tk.Tk()
    Fat32BrowserGUI(root, path)
    root.mainloop()


if __name__ == "__main__":
    main()
