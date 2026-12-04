# TGEEK DDNS 0.3.2-r4 安装说明

适用平台：OpenWrt 25.12.x，x86/64（APK，`x86_64`）。

## 本次修复

修正 `tgeek-ddns check` 请求云 API 时 Python 报错 `LookupError: unknown encoding: idna`。APK 依赖清单补齐 `python3-idna`、`python3-uuid` 和 `python3-codecs`，分别覆盖 HTTPS 域名 IDNA 编码、脚本导入的 UUID 模块和编码模块。其余依赖包含 `ca-bundle`、`libc`、`luci-base`、`python3-light`、`python3-openssl`、`python3-urllib`、`rpcd`。

## 安装

1. 将 APK 上传到路由器 `/tmp`，确保路由器的软件源可访问且与固件版本匹配。
2. 执行：

```sh
apk update
apk add --allow-untrusted /tmp/luci-app-tgeekddns-0.3.2-r4.apk
```

`apk` 会按包内声明从已配置的软件源安装缺少的依赖。`--allow-untrusted` 适用于尚未把此包签名公钥配置为系统信任密钥的情况；如已信任该签名密钥，可去掉此选项。

## 验证

```sh
tgeek-ddns check
tgeek-ddns sync
```

`check` 用于检查接口地址及云端记录；确认配置正确后再运行 `sync`。

## 文件与签名

- `luci-app-tgeekddns-0.3.2-r4.apk`：OpenWrt 25.12 x86/64 安装包。
- `tgeek-ddns.pem`：对应的**公钥**，用于包签名验证。私钥不随包发布，也不应上传到仓库。

APK SHA-256：`1429021fef46f2feb09b58b583e7f8f55f1c0afec383d590fc0344f928074131`
