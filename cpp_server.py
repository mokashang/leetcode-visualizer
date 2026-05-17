#!/usr/bin/env xcrun python3
"""
Local C++ tracer for the LeetCode code visualizer.

Compiles user C++ with clang++ -g -O0, then drives lldb's Python API to
step through line-by-line, capturing local variables (including STL
containers and the helper types ListNode* / TreeNode*) at every step.
Serves results as JSON on http://127.0.0.1:8765.

Run:
    xcrun python3 cpp_server.py
    # or
    ./run_cpp_server.sh

Requires: macOS + Xcode Command Line Tools (`xcode-select --install`).
"""

import os
import sys
import json
import shutil
import tempfile
import subprocess
import traceback
import re
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

# --- lldb Python bindings ----------------------------------------------------
try:
    _lldb_py = subprocess.check_output(["lldb", "-P"], text=True).strip()
    sys.path.insert(0, _lldb_py)
    import lldb  # type: ignore
except Exception as e:
    sys.stderr.write(
        "ERROR: couldn't load lldb's Python bindings.\n"
        " - Install Xcode CLT: xcode-select --install\n"
        " - Run with `xcrun python3 cpp_server.py` (not brew Python)\n"
        f" - Underlying: {e}\n"
    )
    sys.exit(1)

PORT = 8765
MAX_STEPS = 5000
COMPILE_TIMEOUT = 10  # seconds
TRACE_TIMEOUT = 30    # wall-clock seconds for the whole stepping loop
MAX_DEPTH = 6
MAX_LIST = 200
MAX_DICT = 100
MAX_STR = 200

# --- Prelude (lives in its own header so debug info attributes its lines to
#     a different file, making the user-vs-stdlib filter easy). --------------
LEETCODE_PRELUDE = r"""#pragma once
#include <vector>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <map>
#include <set>
#include <queue>
#include <stack>
#include <deque>
#include <list>
#include <iostream>
#include <algorithm>
#include <numeric>
#include <climits>
#include <cmath>
#include <utility>
#include <functional>
#include <bitset>
#include <sstream>
#include <optional>
#include <type_traits>

struct ListNode {
    int val;
    ListNode *next;
    ListNode() : val(0), next(nullptr) {}
    ListNode(int x) : val(x), next(nullptr) {}
    ListNode(int x, ListNode *next) : val(x), next(next) {}
};

struct TreeNode {
    int val;
    TreeNode *left;
    TreeNode *right;
    TreeNode() : val(0), left(nullptr), right(nullptr) {}
    TreeNode(int x) : val(x), left(nullptr), right(nullptr) {}
    TreeNode(int x, TreeNode *left, TreeNode *right) : val(x), left(left), right(right) {}
};

using namespace std;

// ============ Test-input helpers (used by auto-generated main) ============

inline ListNode* buildLinkedList(const vector<int>& v) {
    if (v.empty()) return nullptr;
    ListNode* head = new ListNode(v[0]);
    ListNode* cur = head;
    for (size_t i = 1; i < v.size(); i++) {
        cur->next = new ListNode(v[i]);
        cur = cur->next;
    }
    return head;
}

inline TreeNode* buildTree(const vector<optional<int>>& v) {
    if (v.empty() || !v[0].has_value()) return nullptr;
    TreeNode* root = new TreeNode(*v[0]);
    queue<TreeNode*> q;
    q.push(root);
    size_t i = 1;
    while (!q.empty() && i < v.size()) {
        TreeNode* n = q.front(); q.pop();
        if (i < v.size() && v[i].has_value()) {
            n->left = new TreeNode(*v[i]);
            q.push(n->left);
        }
        i++;
        if (i < v.size() && v[i].has_value()) {
            n->right = new TreeNode(*v[i]);
            q.push(n->right);
        }
        i++;
    }
    return root;
}

// item printing without newline (mutually recursive for nested vectors)
template<typename T> inline void _printItem(const T& x);

template<typename T>
inline void _printItem(const vector<T>& v) {
    cout << "[";
    for (size_t i = 0; i < v.size(); i++) {
        if (i) cout << ",";
        _printItem(v[i]);
    }
    cout << "]";
}

template<typename T>
inline void _printItem(const T& x) {
    if constexpr (is_same_v<T, string>) cout << "\"" << x << "\"";
    else if constexpr (is_same_v<T, char>) cout << "'" << x << "'";
    else if constexpr (is_same_v<T, bool>) cout << (x ? "true" : "false");
    else cout << x;
}

// printResult: top-level dispatcher, adds newline
template<typename T>
inline void printResult(const T& x) {
    _printItem(x);
    cout << endl;
}

inline void printResult(ListNode* head) {
    cout << "[";
    bool first = true;
    while (head) {
        if (!first) cout << ",";
        cout << head->val;
        first = false;
        head = head->next;
    }
    cout << "]" << endl;
}

inline void printResult(TreeNode* root) {
    if (!root) { cout << "[]" << endl; return; }
    vector<string> out;
    queue<TreeNode*> q;
    q.push(root);
    while (!q.empty()) {
        TreeNode* n = q.front(); q.pop();
        if (n) {
            out.push_back(to_string(n->val));
            q.push(n->left);
            q.push(n->right);
        } else {
            out.push_back("null");
        }
    }
    while (!out.empty() && out.back() == "null") out.pop_back();
    cout << "[";
    for (size_t i = 0; i < out.size(); i++) {
        if (i) cout << ",";
        cout << out[i];
    }
    cout << "]" << endl;
}
"""


# --- Variable serialization --------------------------------------------------
def serialize_value(var, depth=0, seen=None):
    if seen is None:
        seen = set()
    if depth >= MAX_DEPTH:
        return {"type": "trunc"}
    if not var.IsValid():
        return {"type": "object", "class": "?", "repr": "<invalid>"}

    type_obj = var.GetType()
    type_name = var.GetTypeName() or ""
    canonical = type_obj.GetCanonicalType().GetName() or ""
    basic = type_obj.GetBasicType()

    # Primitives ---------------------------------------------------
    if basic == lldb.eBasicTypeBool:
        return {"type": "bool", "value": bool(var.GetValueAsUnsigned())}
    if basic in (lldb.eBasicTypeChar, lldb.eBasicTypeSignedChar,
                 lldb.eBasicTypeUnsignedChar):
        v = var.GetValueAsSigned()
        try:
            ch = chr(v) if 0 < v < 128 else None
        except Exception:
            ch = None
        disp = ch if ch and ch.isprintable() else str(v)
        return {"type": "str", "value": disp}
    if basic in (
        lldb.eBasicTypeShort, lldb.eBasicTypeUnsignedShort,
        lldb.eBasicTypeInt, lldb.eBasicTypeUnsignedInt,
        lldb.eBasicTypeLong, lldb.eBasicTypeUnsignedLong,
        lldb.eBasicTypeLongLong, lldb.eBasicTypeUnsignedLongLong,
    ):
        return {"type": "int", "value": var.GetValueAsSigned()}
    if basic in (lldb.eBasicTypeFloat, lldb.eBasicTypeDouble,
                 lldb.eBasicTypeLongDouble):
        return {"type": "float", "value": var.GetValueAsDouble()}
    if basic == lldb.eBasicTypeVoid:
        return {"type": "None"}

    # std::string --------------------------------------------------
    if "basic_string" in canonical or "std::string" in canonical:
        s = var.GetSummary() or ""
        if s.startswith('"') and s.endswith('"'):
            s = s[1:-1]
        if len(s) > MAX_STR:
            s = s[:MAX_STR] + "…"
        return {"type": "str", "value": s}

    # Pointers (ListNode*, TreeNode*, char*, generic) --------------
    if type_obj.IsPointerType():
        ptr_val = var.GetValueAsUnsigned()
        if ptr_val == 0:
            return {"type": "None"}
        pointee = type_obj.GetPointeeType()
        pname = pointee.GetName() or ""

        if "ListNode" in pname:
            return _walk_linked_list(var, depth)
        if "TreeNode" in pname:
            return {"type": "tree", "tree": _walk_tree(var, depth)}
        if pointee.GetBasicType() in (lldb.eBasicTypeChar,
                                       lldb.eBasicTypeSignedChar,
                                       lldb.eBasicTypeUnsignedChar):
            s = var.GetSummary() or ""
            if s.startswith('"') and s.endswith('"'):
                s = s[1:-1]
            return {"type": "str", "value": s}

        if ptr_val in seen:
            return {"type": "cycle", "repr": hex(ptr_val)}
        seen2 = seen | {ptr_val}
        deref = var.Dereference()
        return {
            "type": "object",
            "class": pname + "*",
            "repr": hex(ptr_val),
            "fields": [["*", serialize_value(deref, depth + 1, seen2)]] if deref.IsValid() else [],
        }

    # C arrays -----------------------------------------------------
    if type_obj.IsArrayType():
        return _children_to_list(var, depth, seen, "array")

    # STL containers (libc++ on macOS) -----------------------------
    cl = canonical

    # vector / deque / list / array
    if "vector<" in cl:
        return _children_to_list(var, depth, seen, "vector")
    if "priority_queue" in cl:
        c = var.GetChildMemberWithName("c")
        if c.IsValid():
            res = _children_to_list(c, depth, seen, "priority_queue")
            return res
    if "deque<" in cl:
        return _children_to_list(var, depth, seen, "deque")
    if "::array<" in cl:
        return _children_to_list(var, depth, seen, "array")
    if "std::__1::list<" in cl or "std::list<" in cl:
        return _children_to_list(var, depth, seen, "list")

    # queue / stack are adapters around a deque
    if "queue<" in cl and "priority_queue" not in cl:
        c = var.GetChildMemberWithName("c")
        if c.IsValid():
            return _children_to_list(c, depth, seen, "queue")
    if "stack<" in cl:
        c = var.GetChildMemberWithName("c")
        if c.IsValid():
            return _children_to_list(c, depth, seen, "stack")

    # map / unordered_map (not multimap—still works, just key duplicates)
    if "unordered_map<" in cl or "::map<" in cl:
        return _children_to_dict(var, depth, seen)
    if "unordered_set<" in cl or "::set<" in cl:
        return _children_to_set(var, depth, seen)

    # pair
    if "::pair<" in cl:
        first = var.GetChildMemberWithName("first")
        second = var.GetChildMemberWithName("second")
        return {"type": "tuple", "items": [
            serialize_value(first, depth + 1, seen),
            serialize_value(second, depth + 1, seen),
        ]}

    # Generic struct / class --------------------------------------
    tc = type_obj.GetTypeClass()
    if tc in (lldb.eTypeClassStruct, lldb.eTypeClassClass,
              lldb.eTypeClassUnion):
        n = var.GetNumChildren()
        fields = []
        for i in range(min(n, 20)):
            ch = var.GetChildAtIndex(i)
            nm = ch.GetName() or f"<{i}>"
            fields.append([nm, serialize_value(ch, depth + 1, seen)])
        return {"type": "object", "class": type_name, "fields": fields}

    # Last resort
    val_str = var.GetValue() or var.GetSummary() or ""
    return {"type": "object", "class": type_name, "repr": val_str[:200]}


def _children_to_list(var, depth, seen, subtype):
    n = var.GetNumChildren()
    items = []
    for i in range(min(n, MAX_LIST)):
        items.append(serialize_value(var.GetChildAtIndex(i), depth + 1, seen))
    return {"type": "list", "subtype": subtype, "items": items,
            "length": n, "truncated": n > MAX_LIST}


def _children_to_dict(var, depth, seen):
    n = var.GetNumChildren()
    items = []
    for i in range(min(n, MAX_DICT)):
        ch = var.GetChildAtIndex(i)
        key = ch.GetChildMemberWithName("first")
        val = ch.GetChildMemberWithName("second")
        if not key.IsValid():
            # Older lldb may wrap in __cc; try harder
            cc = ch.GetChildMemberWithName("__cc_")
            if not cc.IsValid():
                cc = ch.GetChildMemberWithName("__cc")
            if cc.IsValid():
                key = cc.GetChildMemberWithName("first")
                val = cc.GetChildMemberWithName("second")
        if not key.IsValid():
            items.append([serialize_value(ch, depth + 1, seen), {"type": "None"}])
            continue
        items.append([
            serialize_value(key, depth + 1, seen),
            serialize_value(val, depth + 1, seen),
        ])
    return {"type": "dict", "items": items, "length": n}


def _children_to_set(var, depth, seen):
    n = var.GetNumChildren()
    items = []
    for i in range(min(n, MAX_DICT)):
        items.append(serialize_value(var.GetChildAtIndex(i), depth + 1, seen))
    return {"type": "set", "items": items, "length": n}


def _walk_linked_list(head_var, depth):
    nodes, visited, cycle = [], set(), False
    cur = head_var
    while cur.IsValid() and cur.GetValueAsUnsigned() != 0:
        addr = cur.GetValueAsUnsigned()
        if addr in visited:
            cycle = True
            break
        visited.add(addr)
        if len(nodes) >= 100:
            break
        deref = cur.Dereference()
        val = deref.GetChildMemberWithName("val")
        nodes.append(serialize_value(val, depth + 2))
        cur = deref.GetChildMemberWithName("next")
    return {"type": "linkedlist", "nodes": nodes, "cycle": cycle}


def _walk_tree(node_var, depth, level=0):
    if not node_var.IsValid() or node_var.GetValueAsUnsigned() == 0:
        return None
    if level > 12:
        return None
    deref = node_var.Dereference()
    return {
        "val": serialize_value(deref.GetChildMemberWithName("val"), depth + 2),
        "left": _walk_tree(deref.GetChildMemberWithName("left"), depth, level + 1),
        "right": _walk_tree(deref.GetChildMemberWithName("right"), depth, level + 1),
    }


# --- Compile + trace ---------------------------------------------------------
def trace_cpp(source_code, user_line_count=0):
    work_dir = tempfile.mkdtemp(prefix="leetviz_")
    try:
        result = _do_trace(source_code, work_dir)
        # If a user line cutoff is provided, drop steps that fell outside the
        # user-visible portion of the code (i.e. the auto-generated main).
        if user_line_count and result.get("trace"):
            result["trace"] = [s for s in result["trace"]
                               if s.get("lineno", 0) <= user_line_count]
        return result
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _do_trace(source_code, work_dir):
    prelude_path = os.path.join(work_dir, "prelude.h")
    source_path = os.path.join(work_dir, "source.cpp")
    bin_path = os.path.join(work_dir, "program")

    with open(prelude_path, "w") as f:
        f.write(LEETCODE_PRELUDE)
    with open(source_path, "w") as f:
        f.write('#include "prelude.h"\n')
        f.write(source_code)
        if not source_code.endswith("\n"):
            f.write("\n")

    # Compile
    try:
        proc = subprocess.run(
            ["clang++", "-g", "-O0", "-std=c++17",
             "-Wno-everything",
             "-fno-inline", "-fno-omit-frame-pointer",
             source_path, "-o", bin_path],
            capture_output=True, text=True, timeout=COMPILE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return {"trace": [], "output": "", "error": {
            "type": "CompileTimeout",
            "message": f"compilation exceeded {COMPILE_TIMEOUT}s",
            "lineno": 0,
        }}
    if proc.returncode != 0:
        msg = proc.stderr or proc.stdout
        # rewrite paths to make errors readable
        msg = msg.replace(source_path, "<your code>").replace(prelude_path, "<prelude>")
        return {"trace": [], "output": "", "error": {
            "type": "CompileError",
            "message": msg,
            "lineno": _parse_error_lineno(proc.stderr or proc.stdout, source_path),
        }}

    debugger = lldb.SBDebugger.Create()
    debugger.SetAsync(False)
    target = debugger.CreateTarget(bin_path)
    if not target:
        lldb.SBDebugger.Destroy(debugger)
        return {"trace": [], "output": "", "error": {
            "type": "LLDBError", "message": "Failed to create target", "lineno": 0,
        }}

    target.BreakpointCreateByName("main")

    launch_info = lldb.SBLaunchInfo([])
    launch_info.SetWorkingDirectory(work_dir)
    err = lldb.SBError()
    process = target.Launch(launch_info, err)
    if not err.Success() or not process:
        lldb.SBDebugger.Destroy(debugger)
        return {"trace": [], "output": "", "error": {
            "type": "LaunchError",
            "message": err.GetCString() or "process launch failed",
            "lineno": 0,
        }}

    src_real = os.path.realpath(source_path)
    trace = []
    output_so_far = ""
    start = time.time()

    def drain_output():
        nonlocal output_so_far
        while True:
            chunk = process.GetSTDOUT(4096)
            if not chunk:
                break
            output_so_far += chunk

    def frame_is_user(frame):
        le = frame.GetLineEntry()
        if not le.IsValid():
            return False
        fs = le.GetFileSpec()
        if not fs.IsValid():
            return False
        try:
            return os.path.realpath(str(fs)) == src_real
        except Exception:
            return False

    def is_in_user(thread):
        return thread.GetNumFrames() > 0 and frame_is_user(thread.GetFrameAtIndex(0))

    def capture(thread):
        drain_output()
        stack = []
        for i in range(thread.GetNumFrames()):
            f = thread.GetFrameAtIndex(i)
            if not frame_is_user(f):
                break  # stop at first non-user (frames are inner-first)
            # subtract 1 for the `#include "prelude.h"` line we inserted
            user_line = max(0, f.GetLineEntry().GetLine() - 1)
            variables = f.GetVariables(True, True, False, True)
            locals_dict = {}
            for j in range(variables.GetSize()):
                v = variables.GetValueAtIndex(j)
                name = v.GetName()
                if not name:
                    continue
                try:
                    locals_dict[name] = serialize_value(v)
                except Exception as ex:
                    locals_dict[name] = {"type": "object", "class": "?",
                                          "repr": f"<serialize error: {ex}>"}
            stack.append({
                "function": f.GetFunctionName() or "?",
                "lineno": user_line,
                "locals": locals_dict,
            })
        top = thread.GetFrameAtIndex(0)
        return {
            "event": "line",
            "lineno": max(0, top.GetLineEntry().GetLine() - 1),
            "function": top.GetFunctionName() or "?",
            "stack": stack,
            "output": output_so_far,
        }

    final_error = None
    try:
        while True:
            if time.time() - start > TRACE_TIMEOUT:
                trace.append({"event": "limit", "lineno": 0, "function": "",
                              "stack": [], "output": output_so_far})
                break
            state = process.GetState()
            if state in (lldb.eStateExited, lldb.eStateCrashed,
                         lldb.eStateDetached, lldb.eStateInvalid):
                break
            if state != lldb.eStateStopped:
                break

            thread = process.GetSelectedThread()
            if not thread or thread.GetStopReason() == lldb.eStopReasonInvalid:
                break

            # Climb out of stdlib until we're in user code (or process exits).
            climb = 0
            while not is_in_user(thread) and process.GetState() == lldb.eStateStopped:
                thread.StepOut()
                climb += 1
                if climb > 50:
                    break
            if process.GetState() != lldb.eStateStopped:
                break
            if not is_in_user(thread):
                break

            trace.append(capture(thread))
            if len(trace) >= MAX_STEPS:
                trace.append({"event": "limit", "lineno": 0, "function": "",
                              "stack": [], "output": output_so_far})
                break

            thread.StepInto()
        drain_output()
    except Exception as e:
        final_error = {
            "type": type(e).__name__,
            "message": f"{e}\n{traceback.format_exc()}",
            "lineno": 0,
        }
    finally:
        try:
            process.Kill()
        except Exception:
            pass
        lldb.SBDebugger.Destroy(debugger)

    return {"trace": trace, "output": output_so_far, "error": final_error}


def _parse_error_lineno(stderr, source_path):
    basename = os.path.basename(source_path)
    m = re.search(re.escape(basename) + r":(\d+):", stderr or "")
    if m:
        return max(0, int(m.group(1)) - 1)  # -1 for our prelude include
    return 0


# --- HTTP server -------------------------------------------------------------
class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {self.command} {self.path}\n")

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {
                "ok": True,
                "lldb": lldb.SBDebugger.GetVersionString().splitlines()[0],
            })
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/run_cpp":
            self._send_json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid json"})
            return
        code = payload.get("code") or ""
        user_line_count = int(payload.get("user_line_count") or 0)
        try:
            result = trace_cpp(code, user_line_count=user_line_count)
        except Exception as e:
            result = {"trace": [], "output": "", "error": {
                "type": type(e).__name__,
                "message": f"{e}\n{traceback.format_exc()}",
                "lineno": 0,
            }}
        self._send_json(200, result)

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)


def main():
    print(f"C++ tracer listening on http://127.0.0.1:{PORT}")
    print(f"lldb: {lldb.SBDebugger.GetVersionString().splitlines()[0]}")
    print("Open index.html and pick C++ from the language dropdown.")
    print("Ctrl+C to stop.\n")
    try:
        ThreadedHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nbye.")


if __name__ == "__main__":
    main()
