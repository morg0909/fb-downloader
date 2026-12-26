[app]
title = FB Video Downloader
package.name = fbdl
package.domain = com.fbdl
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,json
version = 1.0.0
requirements = python3,kivy==2.2.0,cython==0.29.33
orientation = portrait
fullscreen = 0
android.permissions = INTERNET,WRITE_EXTERNAL_STORAGE,READ_EXTERNAL_STORAGE
android.api = 33
android.sdk = 24
android.buildtools = 30.0.3
android.minapi = 21
android.ndk = 25b
p4a.branch = release-2022.12.20
android.archs = arm64-v8a,armeabi-v7a
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 1
