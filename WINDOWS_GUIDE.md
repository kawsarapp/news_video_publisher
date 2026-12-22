# Windows 10 / 11 Edition — Quick Start Guide (বাংলা + English)

এই ভার্সনটি **Native Windows 10/11**-এর জন্য বিশেষভাবে তৈরি — এতে **DDEV লাগবে না**, কোনো Linux কমান্ড লিখতে হবে না!

## মাত্র ২ ক্লিকে চালু করুন

### ধাপ ১: প্রয়োজনীয় টুল ইনস্টল (শুধু প্রথমবার)
1. প্রজেক্ট ফোল্ডারে থাকা **`1_Install_Windows_Tools.bat`** ফাইলে ডাবল-ক্লিক করুন।
   * এটি Windows-এর `winget` দিয়ে স্বয়ংক্রিয়ভাবে **Python 3.12, `uv`, FFmpeg এবং Docker Desktop** (যেগুলো নেই) ইনস্টল করে দেবে।
2. **Docker Desktop** একবার ওপেন করুন (যাতে নিচের ট্রেতে Docker Engine Running দেখায়)।

### ধাপ ২: সিস্টেম চালু করুন
1. **`2_Start_Publisher.bat`** ফাইলে ডাবল-ক্লিক করুন।
2. এটি স্বয়ংক্রিয়ভাবে:
   * Python `.venv` ও সব প্যাকেজ ইনস্টল করবে,
   * `docker-compose.windows.yml` দিয়ে **PostgreSQL 16 (`127.0.0.1:5432`) + Redis 7 (`127.0.0.1:6379`)** চালু করবে,
   * ডাটাবেস টেবিল তৈরি করবে,
   * ব্যাকগ্রাউন্ডে **Watcher + ARQ Worker + Live Dashboard** চালু করে আপনার ব্রাউজারে **http://127.0.0.1:8787** ওপেন করে দেবে!

### ধাপ ৩: বন্ধ করতে চাইলে
* **`3_Stop_Publisher.bat`** ফাইলে ডাবল-ক্লিক করুন।

## ড্যাশবোর্ডে প্রথম সেটআপ
1. **Tab 4 (`API Keys & Settings`)**: আপনার OpenAI / Gemini API কী দিন; চাইলে Optional Cloudflare R2 ও GPU Fast Optimizer (`ON`/`OFF`) সেট করুন।
2. **Tab 2 (`Channels & Pages`)**: `secrets/youtube_client_secret.json` রেখে **`+ Sign in with Google`** ক্লিক করে যত খুশি YouTube চ্যানেল যোগ করুন (বারবার লগইন চাইবে না), এবং Facebook Page কানেক্ট করুন।
3. **Tab 7 (`Help & Guide`)**: প্রতিটি বাটনের বাংলা + English গাইড ও লাইভ টুল স্ট্যাটাস দেখুন।
