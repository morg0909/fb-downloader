[app]
title = FB Video Downloader
package.name = fbdl
package.domain = com.fbdl
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,json
version = 1.0.0
requirements = python3==3.10.12,hostpython3==3.10.12,kivy==2.3.0,cython==0.29.33
orientation = portrait
fullscreen = 0
android.permissions = INTERNET,WRITE_EXTERNAL_STORAGE,READ_EXTERNAL_STORAGE
android.api = 33
android.sdk = 24
android.build_tools = 35.0.0
android.skip_update = True
android.minapi = 21
android.ndk = 25b
p4a.branch = develop
android.archs = arm64-v8a
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 1
