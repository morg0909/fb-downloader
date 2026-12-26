import os
import threading

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.progressbar import ProgressBar
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput

import fb_dl


class FBDownloaderApp(App):
    def build(self):
        Window.clearcolor = (0.08, 0.08, 0.12, 1)
        self.title = "FB Video Downloader"

        root = BoxLayout(orientation="vertical", padding=16, spacing=10)

        root.add_widget(Label(
            text="[b]FB Video Downloader[/b]",
            markup=True, font_size=24, color=(1, 1, 1, 1),
            size_hint_y=None, height=50,
        ))

        self.url_input = TextInput(
            hint_text="Paste Facebook URL...",
            multiline=False, size_hint_y=None, height=55,
            padding=[12, 12], font_size=15,
        )
        root.add_widget(self.url_input)

        self.download_btn = Button(
            text="Download", size_hint_y=None, height=60,
            font_size=18, background_color=(0.2, 0.55, 1.0, 1),
        )
        self.download_btn.bind(on_press=self._on_download)
        root.add_widget(self.download_btn)

        self.progress = ProgressBar(max=100, value=0, size_hint_y=None, height=30)
        root.add_widget(self.progress)

        self.status_label = Label(
            text="Ready", size_hint_y=None, height=35,
            font_size=14, color=(0.9, 0.9, 0.9, 1),
        )
        root.add_widget(self.status_label)

        log_scroll = ScrollView(size_hint=(1, 1))
        self.log_label = Label(
            text="", size_hint_y=None,
            halign="left", valign="top",
            text_size=(Window.width - 40, None),
            color=(0.7, 0.7, 0.7, 1), font_size=11,
        )
        self.log_label.bind(texture_size=self._on_log_size)
        log_scroll.add_widget(self.log_label)
        root.add_widget(log_scroll)

        return root

    def _on_log_size(self, instance, value):
        instance.size = value

    def _append_log(self, msg):
        def _do(_dt):
            lines = (self.log_label.text or "").split("\n")
            lines.append(msg)
            if len(lines) > 120:
                lines = lines[-120:]
            self.log_label.text = "\n".join(lines)
        Clock.schedule_once(_do)

    def _set_status(self, msg):
        Clock.schedule_once(lambda dt: setattr(self.status_label, "text", msg))

    def _set_progress(self, pct):
        Clock.schedule_once(lambda dt: setattr(self.progress, "value", min(100, pct)))

    def _set_btn(self, enabled):
        Clock.schedule_once(
            lambda dt: setattr(self.download_btn, "disabled", not enabled)
        )

    def _on_download(self, instance):
        url = self.url_input.text.strip()
        if not url:
            self._set_status("Please enter a URL")
            return
        if not url.startswith(("http://", "https://")):
            url = "https://" + url

        self._set_btn(False)
        self._set_status("Starting...")
        self._set_progress(0)
        self._append_log(f"URL: {url}")

        threading.Thread(
            target=self._do_download, args=(url,), daemon=True
        ).start()

    def _do_download(self, url):
        try:
            dl_dir = self._get_dl_dir()
            self._append_log(f"Save dir: {dl_dir}")

            def on_progress(current, total):
                if total > 0:
                    pct = (current / total) * 100.0
                    self._set_progress(pct)
                    self._set_status(
                        f"{current/1048576:.1f} / {total/1048576:.1f} MB"
                    )

            def on_log(msg):
                self._append_log(msg)

            ok = fb_dl.download_video(
                url, dl_dir, progress_cb=on_progress, log_cb=on_log
            )

            if ok:
                self._set_status("Download complete")
                self._set_progress(100)
            else:
                self._set_status("Download failed")
                self._set_progress(0)

        except Exception as e:
            self._append_log(f"Error: {e}")
            self._set_status(f"Error: {str(e)[:40]}")
        finally:
            self._set_btn(True)

    def _get_dl_dir(self):
        for c in (
            "/storage/emulated/0/Download",
            "/sdcard/Download",
            os.path.join(os.path.expanduser("~"), "Downloads"),
        ):
            try:
                if os.path.isdir(c) or os.path.isdir(os.path.dirname(c)):
                    os.makedirs(c, exist_ok=True)
                    return c
            except Exception:
                continue
        d = os.path.join(os.path.expanduser("~"), "Downloads")
        os.makedirs(d, exist_ok=True)
        return d


if __name__ == "__main__":
    try:
        from android.permissions import request_permissions, Permission
        request_permissions([
            Permission.INTERNET,
            Permission.WRITE_EXTERNAL_STORAGE,
            Permission.READ_EXTERNAL_STORAGE,
        ])
    except ImportError:
        pass
    FBDownloaderApp().run()
