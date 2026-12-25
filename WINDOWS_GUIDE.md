# Windows 10 / 11 Edition — Quick Start Guide (বাংলা + English)

এই ভার্সনটি **Native Windows 10/11**-এর জন্য বিশেষভাবে তৈরি — এতে **DDEV লাগবে না**, কোনো Linux কমান্ড লিখতে হবে না!

## সবচেয়ে সহজ উপায়: ১-ক্লিক `.exe` ইনস্টলার (Recommended)
1. GitHub Releases থেকে **`NewsVideoPublisher-Setup-v1.3.0.exe`** ডাউনলোড করে ডাবল-ক্লিক করুন।
2. **Next → Next → Install** দিন — এটি অটোমেটিক `C:\NewsVideoPublisher`-এ ইনস্টল করে, Desktop ও Start Menu শর্টকাট তৈরি করে, Windows LongPaths চালু করে এবং প্রথমবার প্রয়োজনীয় টুল সেটআপ করে দেবে।
3. ব্রাউজারে **http://127.0.0.1:8787** ওপেন হলে প্রথমে আপনার **Admin অ্যাকাউন্ট Register** করুন।

## অথবা Portable ZIP দিয়ে মাত্র ২ ক্লিকে চালু করুন

### ধাপ ১: প্রয়োজনীয় টুল ও পারমিশন অটো-ইনস্টল (শুধু প্রথমবার)
1. প্রজেক্ট ফোল্ডারটি `C:\NewsVideoPublisher` বা `D:\NewsVideoPublisher`-এ রাখুন *(Read-only `Program Files`-এ নয়)*।
2. **`1_Install_Windows_Tools.bat`** ফাইলে ডাবল-ক্লিক করুন এবং UAC প্রম্পটে **Yes** দিন:
   * অটোমেটিক ডাউনলোড করা ফাইলের Windows ব্লক (`Unblock-File`) ও ফোল্ডার পারমিশন (`icacls`) ফিক্স করবে,
   * Microsoft Store-এর ফেক `WindowsApps\python.exe` এড়িয়ে আসল **Python 3.12, `uv`, FFmpeg ও Docker Desktop** ইনস্টল করবে,
   * `docker-users` গ্রুপ, WSL2 **4GB RAM লিমিট** (`.wslconfig`), এবং **Windows LongPaths (>260 chars)** অটোমেটিক এনাবল করে Python `.venv` ও সব প্যাকেজ ইনস্টল করে দেবে,
   * পুরো ইনস্টল লগ `data\logs\windows_install.log`-এ সেভ করবে।

### ধাপ ২: সিস্টেম চালু করুন
1. **`2_Start_Publisher.bat`** ফাইলে ডাবল-ক্লিক করুন।
2. এটি স্বয়ংক্রিয়ভাবে:
   * UTF-8 বাংলা সাপোর্ট (`PYTHONUTF8=1`) চালু করবে,
   * Docker Desktop বন্ধ থাকলে নিজে থেকেই ওপেন করবে,
   * `docker-compose.windows.yml` দিয়ে কনফ্লিক্ট-ফ্রি পোর্টে **PostgreSQL 16 (`127.0.0.1:54332`) + Redis 7 (`127.0.0.1:6379`)** চালু করবে,
   * ডাটাবেস টেবিল তৈরি ও ডুপ্লিকেট প্রসেস ক্লিন করে **Watcher + ARQ Worker + Live Dashboard** চালু করে আপনার ব্রাউজারে **http://127.0.0.1:8787** ওপেন করে দেবে!

### ধাপ ৩: বন্ধ করতে চাইলে
* **`3_Stop_Publisher.bat`** ফাইলে ডাবল-ক্লিক করুন।

## ২৪/৭ Windows প্রোডাকশন টিপস (সুপার ফাস্ট ও ঝামেলামুক্ত রাখতে)
* **Export Folder ও Office LAN Network Share সেটআপ:**
  * লোকাল ফোল্ডার (`D:\NewsExports` বা `"Copy as path"`) দিলে সিস্টেম নিজে থেকেই সেই ড্রাইভে `.nvp_processing` বসাবে (১০–১৫ GB ভিডিও ০.০১ সেকেন্ডে মুভ হবে)।
  * **অফিসের Local IP Common Share** হলে mapped drive `Z:\` না দিয়ে Tab 2-এ **`🌐 Connect Office LAN / SMB Share`** ক্লিক করে সরাসরি `\\192.168.x.x\Exports` + Username/Password দিন এবং **`Copy to Local SSD`** মোড সিলেক্ট করুন (অরিজিনাল ফাইল শেয়ারে নিরাপদ থাকবে, আপলোড শেষে লোকাল কপি অটো-ডিলিট হবে)।
* **Windows Sleep বন্ধ রাখুন:** Control Panel → Power Options → *Put the computer to sleep: Never* (অথবা Admin PowerShell-এ `powercfg /change standby-timeout-ac 0`)।
* **Windows Defender Exclusion:** ১০–১৫ GB ভিডিও স্ক্যান লক এড়াতে আপনার Export Folder (যেমন `D:\NewsExports`) Windows Security → Exclusions-এ যোগ করে নিন।
* **Windows Firewall:** প্রথমবার `127.0.0.1:8787` চালু হলে Firewall পপআপে **Allow access** দিন।

## ড্যাশবোর্ডে প্রথম সেটআপ
1. **Tab 4 (`API Keys & Settings`)**: আপনার OpenAI / Gemini API কী দিন; চাইলে Optional Cloudflare R2 ও GPU Fast Optimizer (`ON`/`OFF`) সেট করুন।
2. **Tab 2 (`Channels & Pages`)**: `secrets/youtube_client_secret.json` রেখে **`+ Sign in with Google`** ক্লিক করে যত খুশি YouTube চ্যানেল যোগ করুন (বারবার লগইন চাইবে না), এবং Facebook Page কানেক্ট করুন।
3. **Tab 8 (`Help & Guide`)**: প্রতিটি বাটনের বাংলা + English গাইড ও লাইভ টুল স্ট্যাটাস দেখুন।
