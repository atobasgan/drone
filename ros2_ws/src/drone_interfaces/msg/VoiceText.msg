# stt_node -> command_parser. Tanınan metin + Faz 3 zaman damgaları (MİMARİ 9.3).
# Terminal / telefondan gelen düz metin için /voice/text (std_msgs/String) aynen çalışır.
string metin                               # STT ham çıktısı (normalizasyonu parser yapar)
string kaynak                              # mikrofon | dosya | telefon
string dosya                               # dosya modunda WAV yolu (test eşleştirmesi için)
builtin_interfaces/Time t_konusma_bitti    # t0: VAD konuşma bitti (dosya modunda: dosya alındı)
builtin_interfaces/Time t_stt_bitti        # t1: STT çıktı verdi
float32 konusma_s                          # konuşma parçasının uzunluğu
