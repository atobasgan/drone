# Sirali veya Tekil Komut Listesi (command_parser -> mission_executor)

# --- Gecikme zaman damgalari (uctan uca olcum) ---
builtin_interfaces/Time t_konusma_bitti   # t0: VAD konusma bitti (yazili metinde = t_metin_geldi)
builtin_interfaces/Time t_stt_bitti       # t1: STT cikti verdi (yazili metinde 0)
builtin_interfaces/Time t_metin_geldi     # parser metni aldi
builtin_interfaces/Time t_komut_hazir     # t2: JSON komut hazir

DroneCommand[] adimlar                    # calistirilacak adimlar listesi
bool kuyruga_ekle                         # false ise onceki komutlari iptal et, true ise siraya ekle

# --- Izlenebilirlik (log / geri bildirim) ---
string metin                              # komutun uretildigi normalize metin
string kaynak                             # acil | hizli_yol | onbellek | llm
string ses_kaynagi                        # mikrofon | dosya | telefon | bos (yazili metin)
