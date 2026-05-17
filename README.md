# LeetCode 代码可视化

把 LeetCode 题目代码粘到工具里，**手动或自动**一步步看运行过程中变量、数据结构、调用栈的变化。

支持 **Python** 和 **C++**。

## 一句话用法

直接双击 `index.html` 用浏览器打开就行。
- 写 Python：开箱即用，第一次加载 Python 运行时大约 5-10 秒（Pyodide 缓存后秒开）。
- 写 C++：另外起一下本地服务 —— `./run_cpp_server.sh`（详见下文）。

## 你能看到什么

| 面板 | 内容 |
| --- | --- |
| 代码 | 当前执行行高亮（粉色），return 行绿色，报错行红色 |
| 变量 | 当前作用域所有变量，**这一步刚变化的会闪绿** |
| 数据结构 | 自动识别并渲染：数组（带指针）、2D 网格、字典、集合、链表、二叉树 |
| 调用栈 | 每帧函数名 + 行号 + 局部变量摘要（递归时一目了然） |
| 输出 | 累积的 `print` / `cout` 内容 |

控制：底部 ⏮ ◀ ⏯ ▶ ⏭ + 进度条 + 速度切换（0.25× ~ 10×）。
键盘：`←` / `→` 单步，`空格` 播放/暂停，`Home` / `End` 跳头尾，`⌘/Ctrl + Enter` 运行。

## C++ 设置

C++ 不能在浏览器里真编译（JSCPP 不支持 STL），所以走本地服务的方式：用真 clang++ 编译 + 真 lldb 单步。

**前置：**
- macOS
- Xcode Command Line Tools (`xcode-select --install`)

**启动：**
```bash
cd /path/to/leetcode
./run_cpp_server.sh           # 监听 127.0.0.1:8765
# 或者：xcrun python3 cpp_server.py
```

服务运行时，浏览器顶部状态栏会显示绿色 `C++ 就绪 (lldb-1703...)`，可以直接点运行。`Ctrl+C` 停服务。

**写 C++ 时的几个约定：**
- 必须有 `main()` 函数（自己调一下 `Solution().xxx(...)`）
- 已经自动包含常用头文件（`<vector>` `<unordered_map>` `<queue>` 等）和 `using namespace std;`
- `ListNode` 和 `TreeNode` 帮助类已内置，直接 `new ListNode(1, new ListNode(2))` 就能用
- 单次 trace 最多 5000 步 / 30 秒（超出会截断）
- 编译参数：`-g -O0 -std=c++17 -fno-inline`，确保单步精确

## 文件

| 文件 | 作用 |
| --- | --- |
| `index.html` | 全部前端 —— 编辑器、可视化、控制条 |
| `cpp_server.py` | C++ tracer 服务（用 lldb 的 Python API） |
| `run_cpp_server.sh` | 用对 Python（系统 Python）启动服务的小脚本 |
| `README.md` | 这份文档 |
