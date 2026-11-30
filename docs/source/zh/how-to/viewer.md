# 打开版图查看器

请使用版图生成脚本所用的 SQLite 文件。在仓库根目录运行以下命令，并把示例路径替换成数据库的绝对路径。

```sh
MASKYARD_DATABASE_URL=sqlite:////absolute/path/to/layout.db \
  uv run --locked --extra web uvicorn maskyard.web:app
```

打开 <http://127.0.0.1:8000/> 并选择一个单元。单元页面显示其层次结构和版图。使用 **Fit layout**（缩放至整个版图）、网格和图层开关来查看几何图形。[30 个 MZI 的芯片示例](../examples/mzi.md)包含多层版图。

Web 应用会提供内置资源，并按需生成压缩的几何数据块。SQLite 写入后，对应单元的缓存会在下一次请求时失效。设置 `MASKYARD_LAYOUT_CACHE_DIR` 可更改缓存目录，也可在使用同一数据库配置的环境中运行 `uv run --locked --extra web maskyard-build-render-cache` 来预先生成缓存。

将 `MASKYARD_LAYOUT_LAYER_PROPERTIES` 设置为 KLayout 的 `.lyp` 文件，即可自定义图层的颜色、可见性、轮廓和填充样式。未匹配到的层使用默认样式。除实心和空心外的内置点阵填充使用默认图案。编辑文件后请重新加载查看器。

## 构建 PCell 变体 { #build-pcell-variants }

将构建器传给 `create_app`，即可在查看器中使用它们。配置构建器后，即使数据库里还没有保存任何单元，导航栏也会显示 **Build PCell**（构建 PCell）。构建器必须生成一个已保存到查看器数据库的 `Cell`。`@pdk.pcell` 会负责保存单元和复用变体。普通同步函数需要自行保存单元。

```python
--8<-- "viewer_pcell.py"
```

在仓库根目录运行示例，使用一个本地 Uvicorn 工作进程。

```sh
MASKYARD_DATABASE_URL=sqlite:////absolute/path/to/layout.db \
  uv run --locked --extra web uvicorn --app-dir docs/examples viewer_pcell:app --workers 1
```

打开 <http://127.0.0.1:8000/>，在导航栏中点击 **Build PCell**，选择 `straight` 并提交表单。构建完成后，查看器会打开已保存的单元。提交等效参数时会复用同一个单元。

为可按关键字传入的参数标注 `int`、`float`、`str` 或 `bool`。表单使用 Python 默认值，并从 `Annotated` 元数据读取单位，例如 `maskyard.typing` 中的 `um`、`dbu`、`deg` 和 `rad`。如需自定义标签、说明或验证约束，请使用 Pydantic 的 `Field`。请在 PCell 函数内部获取 ORM 对象，使其归属于当前构建会话。查看器支持普通 PCell 和设置了 `use_writer=True` 的 PCell。使用写入器时，请以 `persist=False` 创建单元。

构建任务逐个运行。查看器在内存中保留有限数量的近期任务记录，重启 Uvicorn 会清除这些记录。已保存的单元会保留在配置的数据库中。

也可以注册使用 `@pdk.pcell(ray=True)` 装饰的 PCell。请安装 `web` 和 `ray` 可选依赖，并确保 Ray 工作进程和查看器能访问同一个数据库。使用 `uv run` 时，加上 `--extra web --extra ray`。如果注册了 Ray PCell 且 Ray 尚未初始化，查看器会在启动时调用 `ray.init()`。如需连接现有集群，请设置 `RAY_ADDRESS`。使用 `ray://` 地址时，还需要安装 `ray[client]`。关闭时，查看器会先完成已接收的构建任务，再关闭由它建立的 Ray 连接。
