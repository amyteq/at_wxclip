# Install guide: tablet WeChat in Redroid

[简体中文](redroid.md) · **English** · [Other setups](../../i18n/README.en.md#choose-a-setup)

An Android tablet (Redroid) runs in a virtual machine on a Mac. You log in to WeChat there, and wx-dlh saves the videos that WeChat has already decrypted in its cache. No proxy or certificate is needed, and it can save the Channels videos of one private chat unattended, one by one. **This is the hardest setup to install.** You should be comfortable with the command line, virtual machines and Docker.

If you have wx-dlh, you can run `wx-dlh setup --check`. The Redroid row checks only the Apple M5 model. Selecting it in `wx-dlh setup` just points to the guide.

| Item | Details |
|---|---|
| System and architecture | Apple M5 Mac, arm64 containers only. Other Apple chips are untested. x86 computers do not work: WeChat crashes before login |
| Verified with | Android 13 and tablet WeChat 8.0.79 in English, 2026-12-29 to 31, on one Mac only |
| You need | [Lima](https://github.com/lima-vm/lima) 2.1.1, adb, [scrcpy](https://github.com/Genymobile/scrcpy), the official arm64 WeChat APK, about 40 GB of disk space and 6 GB of memory |
| What changes | A new dedicated virtual machine, inside which the container runs in privileged mode. The Mac's certificate store and system proxy are not changed |

Know this before you start:

- **It takes the tablet login.** It shares one login slot with a physical tablet, so expect your real tablet to be logged out. Your phone and computer use other slots.
- **Your account is at some risk.** In unattended mode a program does the tapping, and WeChat may restrict the account. One night of the prototype showed no warning, which does not guarantee anything.
- **A clean reinstall has not been verified.** The guide comes from one working machine. Run it one block at a time and stop when a result does not match.

## First-time setup

Follow the [M5 rebuild guide](../redroid-m5.md) (in Chinese). Sections 1 to 7 cover:

1. Create a dedicated virtual machine and prepare its kernel modules and Docker.
2. Take the original graphics libraries out of the base image.
3. Compile the fixed graphics libraries.
4. Build the image.
5. Create the tablet container inside the virtual machine.
6. Check the WeChat APK, install it and log in by scanning the code yourself.
7. Set the screen parameters and check the picture and playback.

You also need wx-dlh on the Mac. Install it as in step 1 of the [macOS guide](macos.en.md#first-time-setup). Then add FFmpeg and Tesseract with its Chinese language data:

```bash
brew install ffmpeg tesseract tesseract-lang
```

## Each time you use it

| Goal | How |
|---|---|
| Save the video that is open now | Open the video on the tablet and run `wx-dlh redroid-save --card-date DATE`, where the date is the one shown on the video, such as `2024-02-29`. Other options are in [section 9](../redroid-m5.md#9-保存当前卡片) (in Chinese) |
| Save the videos of one private chat one by one | Open that chat yourself, then run `wx-dlh redroid-run`. Try 10 first, check them, then go further. See [section 10](../redroid-m5.md#10-在指定单聊中逐卡保存) (in Chinese) |
| Run overnight and stop the virtual machine afterwards | Use `scripts/redroid-m5/night.sh`. See the [script notes](../../scripts/README.md#m5-mac-上的-redroid-平板) (in Chinese) |

## Troubleshooting

| What you see | What to do |
|---|---|
| Sound but a black picture | The graphics libraries or screen parameters are not in effect. Repeat section 7 and check the values that are read back |
| The container keeps restarting | The virtual machine's kernel lacks a module. Check section 1 again |
| Saving reports `incomplete` | The video is not fully cached yet. Stay on it, let it play, and run the command again |
| Saving reports `ambiguous` | The picture could not be matched to exactly one file, so nothing was saved. Try again once transitions or overlays are gone |

## Stop using it

Stopping and undoing the setup is covered in [section 8](../redroid-m5.md#8-按已完成的步骤撤销) (in Chinese).
