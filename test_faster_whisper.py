import time
import sounddevice as sd
from scipy.io.wavfile import write
from faster_whisper import WhisperModel

# --- AYARLAR ---
MODEL_BOYUTU = "base"     # "tiny", "base", "small" (base hız/doğruluk dengesi için en iyisidir)
CIHAZ = "cpu"             # GPU varsa "cuda" yapabilirsin
HESAPLAMA_TIPI = "int8"   # CPU için en hafif ve hızlı mod
KAYIT_SURESI = 4          # Kaç saniye ses kaydedilsin?
ORNEKLEME_HIZI = 16000    # Whisper 16kHz ses bekler
GECICI_SES_DOSYASI = "test_ses.wav"

print("1. faster-whisper modeli yükleniyor...")
baslangic = time.time()
# İlk çalıştırmada model internetten otomatik indirilir (~140 MB)
model = WhisperModel(MODEL_BOYUTU, device=CIHAZ, compute_type=HESAPLAMA_TIPI)
print(f"-> Model yüklendi! (Geçen süre: {time.time() - baslangic:.2f} saniye)\n")

while True:
    input("🎤 Konuşmaya başlamak için [ENTER]'a bas (Çıkmak için Ctrl+C)...")
    
    print(f">> Dinleniyor... ({KAYIT_SURESI} saniye konuşun)")
    ses_verisi = sd.rec(int(KAYIT_SURESI * ORNEKLEME_HIZI), samplerate=ORNEKLEME_HIZI, channels=1, dtype='int16')
    sd.wait() # Kayıt bitene kadar bekle
    print(">> Kayıt bitti, metne dönüştürülüyor...")
    
    # Sesi geçici dosyaya kaydet
    write(GECICI_SES_DOSYASI, ORNEKLEME_HIZI, ses_verisi)
    
    # İşleme süresini ölç
    islem_baslangic = time.time()
    
    # language="tr" belirterek Türkçe'ye zorlayabilir veya None bırakarak otomatik algılatabilirsin
    segments, info = model.transcribe(GECICI_SES_DOSYASI, language="tr", beam_size=5)
    
    metin = " ".join([segment.text for segment in segments]).strip()
    islem_suresi = time.time() - islem_baslangic
    
    print("\n" + "="*40)
    print(f"🗣️ Algılanan Metin : '{metin}'")
    print(f"⚡ İşlem Süresi     : {islem_suresi:.2f} saniye")
    print(f"🌐 Algılanan Dil    : {info.language} (%{info.language_probability * 100:.1f})")
    print("="*40 + "\n")