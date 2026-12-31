#!/bin/bash
# 打飞牛应用包：./build.sh [--sign] [--nosign] [--no-bump]
# 版本号取自根目录 VERSION；打包成功后末位自动 +1 并写回 VERSION（开发迭代用）。
# 正式上架时手动把 VERSION 改为目标版本（如 1.0.0），并用 --no-bump（或 QUARKGROUPSAVE_NO_BUMP=1）固定版本。
# 产物：<输出目录>/quarkgroupsave-<版本>-fnos-all.fpk，默认输出到仓库 dist/packages
# 输出目录可用 QUARKGROUPSAVE_OUTPUT_DIR 覆盖；中间构建在仓库 dist/fnos-build/。
# 签名：把开发者证书放到 .private/fnos/developer.{key,crt}，或用 QUARKGROUPSAVE_SIGN_KEY /
#       QUARKGROUPSAVE_SIGN_CRT 指定路径；都未提供时按 fnpack 已导入的证书处理。
# 每次打包成功后清理本应用的旧包，仅保留最近 QUARKGROUPSAVE_KEEP_PACKAGES 个（默认 3），
# 只匹配 quarkgroupsave-*-fnos-all.fpk，不影响同目录下的其他应用安装包。
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
sign=0
bump="${QUARKGROUPSAVE_NO_BUMP:-0}"
[ "$bump" = 1 ] && bump=0 || bump=1
while [ $# -gt 0 ]; do
    case "$1" in
        --sign) sign=1 ;;
        --nosign) sign=0 ;;
        --no-bump) bump=0 ;;
        *) echo "用法：$0 [--sign] [--nosign] [--no-bump]" >&2; exit 2 ;;
    esac
    shift
done

fail() { echo "✗ $*" >&2; exit 1; }
field() { sed -n "s/^$1[[:space:]]*=[[:space:]]*//p" "$here/manifest" | head -1; }
set_field() { sed -i "s/^$1[[:space:]]*=.*/$1=$2/" "$here/manifest"; }

# 版本号取自 VERSION，打包前把 manifest 的 version / changelog 前缀同步为本次版本
version="$(tr -d '[:space:]' < "$root/VERSION")"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "VERSION 格式应为 x.y.z：$version"
set_field version "$version"
sed -i "s/^changelog[[:space:]]*=.*/changelog=${version}：网关访问路径改为 \/app\/com-quarkgroupsave-app；支持个人夸克账号与本人群聊分享链接自动转存、去重与统一命名；账号头像改由后端同源代取，修复手机端不显示头像；移动端页面左右边距缩小至与顶部间距一致；安装向导按最新界面与功能重写；导入配置后自动刷新全部页面使配置立即生效；设置页新增「使用帮助」入口，打开独立本地帮助页面介绍功能与转存步骤；导出备份兼容手机端（飞牛 App 内优先调起系统保存位置选择，不支持时改用系统分享或复制内容保存，普通浏览器保持直接下载）；飞牛 App 内「外观-跟随系统」自动改为「定时切换」并支持编辑夜间时段；执行记录与资源页名称超链接统一字号、单行居中省略并保留首尾文字；执行记录长文件名默认收起可点「更多」展开；任务与记录列表布局精简优化；新增转存主目录集中管理与配置导入导出；设置页分层折叠、各面板独立保存并显示版本号；账号显示真实昵称与头像；整体界面按 UI 框架统一并支持白天\/黑夜\/自动主题。/" "$here/manifest"

echo "检查包的内容（版本 $version）"
cd "$here"
[ "$(field appname)" = com.quarkgroupsave.app ] || fail "manifest 的 appname 必须是 com.quarkgroupsave.app"
[ "$(field version)" = "$version" ] || fail "manifest 的 version 与 VERSION 不一致（$version）"
launch="$(field desktop_applaunchname)"
node -e 'const c=JSON.parse(require("fs").readFileSync(process.argv[1],"utf8"))[".url"]||{}; if(!c[process.argv[2]]) process.exit(1)' \
    "$here/app/ui/config" "$launch" || fail "app/ui/config 里没有 $launch 入口"
cat "$here/app/ui/config" | grep -q '"gatewaySocket"' || fail "app/ui/config 缺少 gatewaySocket（统一网关入口）"
cat "$here/app/ui/config" | grep -q '"gatewayPrefix"' || fail "app/ui/config 缺少 gatewayPrefix（统一网关入口）"
gwpref="$(node -e 'const c=JSON.parse(require("fs").readFileSync(process.argv[1],"utf8"))[".url"]||{}; const e=Object.values(c)[0]||{}; process.stdout.write(e.gatewayPrefix||"")' "$here/app/ui/config")"
seg="${gwpref##*/}"
printf '%s' "$seg" | grep -Eq '^[a-z]([-a-z0-9]*[a-z0-9])?$' || fail "gatewayPrefix 最后一段不合法（只允许小写字母/数字/连字符，不能带点）：$gwpref"
for f in manifest config/privilege config/resource app/ui/config wizard/* cmd/*; do
    ! LC_ALL=C grep -q $'\r' "$f" || fail "$f 有 Windows 换行（CRLF）"
done
for f in config/privilege config/resource app/ui/config wizard/*; do
    node -e 'JSON.parse(require("fs").readFileSync(process.argv[1],"utf8"))' "$f" 2>/dev/null || fail "$f 不是合法的 JSON"
done
for f in cmd/*; do bash -n "$f" || fail "$f 有语法错误"; done
python3 -m py_compile "$root/server/quarkgroupsave.py" "$root/server/extract.py" "$root/server/quark_save.py" || fail "server 语法错误"
for f in ICON.PNG:64 ICON_256.PNG:256 app/ui/images/icon_64.png:64 app/ui/images/icon_256.png:256; do
    p="$here/${f%%:*}"; want="${f##*:}"
    [ -f "$p" ] || fail "缺少图标 ${f%%:*}"
    got="$(file "$p" | sed -n 's/.*PNG image data, \([0-9]*\) x \([0-9]*\).*/\1x\2/p')"
    [ "$got" = "${want}x${want}" ] || fail "${f%%:*} 应为 ${want}×${want} PNG（现在：${got:-不是 PNG}）"
done

fnpack="$(command -v fnpack || true)"
[ -n "$fnpack" ] || for p in "$HOME/bin/fnpack" /usr/local/bin/fnpack; do [ -x "$p" ] && { fnpack="$p"; break; }; done
[ -n "$fnpack" ] || fail "找不到 fnpack"
"$fnpack" --help 2>&1 | grep -q 'cert ' || fail "fnpack 太旧：需要 1.3.3 以上"

signflags=(--nosign)
if [ "$sign" = 1 ]; then
    key="${QUARKGROUPSAVE_SIGN_KEY:-$root/.private/fnos/developer.key}"
    crt="${QUARKGROUPSAVE_SIGN_CRT:-$root/.private/fnos/developer.crt}"
    if ! [ -f "$key" ] || ! [ -f "$crt" ]; then key="$root/.private/developer.key"; crt="$root/.private/developer.crt"; fi
    if [ -f "$key" ] && [ -f "$crt" ]; then
        openssl x509 -in "$crt" -noout -checkend 0 >/dev/null 2>&1 || fail "开发者证书已过期"
        signflags=(--key "$key" --cert "$crt")
    else
        crt="$(ls "$HOME/.config/fnpack/certificates/"*.crt 2>/dev/null | head -1)"
        [ -n "$crt" ] || fail "没有开发者证书：放进 .private/ 或 fnpack cert import 导入"
        signflags=()
    fi
fi

out="$root/dist"
dest="${QUARKGROUPSAVE_OUTPUT_DIR:-$root/dist/packages}"
mkdir -p "$out" "$dest"
stage="$out/fnos-build"
rm -rf "$stage" 2>/dev/null || true
mkdir -p "$stage/app/server"
(cd "$here" && cp -R manifest ICON.PNG ICON_256.PNG config cmd wizard "$stage/" && cp -R app/ui "$stage/app/")
cp "$root/server/quarkgroupsave.py" "$root/server/extract.py" "$root/server/quark_save.py" "$root/server/index.html" "$stage/app/server/"
cp -R "$root/server/ui" "$stage/app/server/ui"
sed -i "s/__VERSION__/$version/g" "$stage/app/server/index.html"
find "$stage" -name '.DS_Store' -delete
chmod 755 "$stage"/cmd/*
chmod 644 "$stage/app/server/"*
chmod -R u=rwX,go=rX "$stage/app/server/ui"

echo "打包 $version"
(cd "$stage" && "$fnpack" build ${signflags[@]+"${signflags[@]}"} >/dev/null)
[ -f "$stage/com.quarkgroupsave.app.fpk" ] || fail "fnpack 没有产出 com.quarkgroupsave.app.fpk"
fpk="$dest/quarkgroupsave-$version-fnos-all.fpk"
mv -f "$stage/com.quarkgroupsave.app.fpk" "$fpk"

list="$(tar -tzf "$fpk")"
for f in manifest app.tgz cmd/main config/privilege wizard/install ICON.PNG ICON_256.PNG; do
    grep -qx "$f" <<< "$list" || fail "$(basename "$fpk") 里缺 $f"
done
tar -xzOf "$fpk" app.tgz | tar -tzf - | grep -x 'server/quarkgroupsave.py' >/dev/null || fail "包里缺 server/quarkgroupsave.py"
tar -xzOf "$fpk" app.tgz | tar -tzf - | grep -x 'server/index.html' >/dev/null || fail "包里缺 server/index.html"
tar -xzOf "$fpk" app.tgz | tar -tzf - | grep -x 'server/extract.py' >/dev/null || fail "包里缺 server/extract.py"
tar -xzOf "$fpk" app.tgz | tar -tzf - | grep -x 'server/quark_save.py' >/dev/null || fail "包里缺 server/quark_save.py"
for f in server/ui/css/tokens.css server/ui/css/base.css server/ui/css/components.css server/ui/app.css server/ui/ui.js server/ui/skins/default.css server/ui/skins/sunset.css server/ui/skins/ink.css; do
    tar -xzOf "$fpk" app.tgz | tar -tzf - | grep -x "$f" >/dev/null || fail "包里缺 $f"
done
echo "  ✓ $(basename "$fpk")（$(du -h "$fpk" | cut -f1 | tr -d ' ')，$([ "$sign" = 1 ] && echo 已签名 || echo 未签名)）"

# 开发迭代：打包成功后版本号末位 +1 写回 VERSION；--no-bump 时固定不变（上架发布用）
if [ "$bump" = 1 ]; then
    next="${version%.*}.$(( ${version##*.} + 1 ))"
    printf '%s\n' "$next" > "$root/VERSION"
    echo "  下一版本号：$next（已写回 VERSION；用 --no-bump 可固定版本）"
fi

rm -rf "$stage" 2>/dev/null || echo "  中间目录未能自动清理：$stage（可手动删除）"

# 清理旧包：同一应用仅保留最近 3 个（按版本号排序），不动其他应用
keep="${QUARKGROUPSAVE_KEEP_PACKAGES:-3}"
pkgs="$(find "$dest" -maxdepth 1 -type f -name 'quarkgroupsave-*-fnos-all.fpk' | sort -V -r)"
count="$(printf '%s\n' "$pkgs" | grep -c . || true)"
if [ "$count" -gt "$keep" ]; then
    echo "  清理旧包（保留最近 $keep 个）"
    printf '%s\n' "$pkgs" | tail -n "+$((keep + 1))" | while IFS= read -r p; do
        [ -n "$p" ] || continue
        rm -f -- "$p"
        echo "    ✗ 删除 $(basename "$p")"
    done
fi
