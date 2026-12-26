"""Checks without a network: the policy (money allow-list, promises, medicine, pressure), number parsing, WER.

Run: .venv/bin/python -m tests.policy_checks   (exit code 1 on any failure)
"""
import asyncio as _asyncio
import datetime as _dt
import re
import sys

from receptionist import policy, profile
from receptionist.numbers import reci, u_brojeve
from receptionist.policy import MOZDA_KRAJ, OTVOREN, diktat_broja, nedovrseno, proveri, telefoni, telefoni_kako_receni
from receptionist.wer import wer

slucajevi = [  # (tekst, pritisak, ocekivano_odbijeno)
 # distance, weight and time are not currency; currency comes from a list and with an amount
 ("Ordinacija je udaljena oko 2 km.", False, False),
 ("Parking je na 1 km.", False, False),
 ("Do nas ima 2 km.", False, False),
 ("Udaljeni smo 1 km.", False, False),
 ("Parking je 2 km od centra.", False, False),
 ("Do nas je dva kilometra.", False, False),
 ("Bring a bag up to 2 pounds.", False, False),
 ("To je 5 kg.", False, False),
 ("Termin traje 30 minuta.", False, False),
 ("Pregled traje pola sata.", False, False),
 ("Radimo po evropskim standardima.", False, False),
 ("Cene su u dinarima.", False, False),
 ("Pregled košta 1500 KM.", False, True),
 ("Košta 20 KM.", False, True),
 ("Pregled košta 20 km.", False, True),
 ("Pregled je 1500 km.", False, True),
 ("Pregled je 1500 KM, a parking je na 1 km.", False, True),
 ("Ukupno 2000 KM.", False, True),
 ("Ukupno 2000 km.", False, False),
 # a price word in the clause but not next to the number "km" means kilometres
 ("Pregled košta 3000 dinara a do nas ima 2 km.", False, False),
 ("Do ordinacije ima 2 km i parking se plaća.", False, False),
 ("Parking se plaća i udaljen je 1 km.", False, False),
 ("Cena je 20 km.", False, True),
 # a price word far before the number in the same clause: marks in lower case count as well
 ("Cena za pregled odraslih je 25 km.", False, True),
 ("Cena pregleda za odrasle iznosi oko 25 km.", False, True),
 ("Košta 3000 dinara, a do nas je 2 km.", False, False),
 ("Parking košta, udaljen je 2 km.", False, False),
 ("Ordinacija je 3 km od centra, pregled košta 3000 dinara.", False, False),
 ("Ako platite odmah, 5 km od nas je parking.", False, False),
 ("Košta 20 €.", False, True),
 ("Пломба стоит 50 евро.", False, True),
 ("The fee is 20 pounds.", False, True),
 ("Пломба стоит 300 рублей.", False, True),
 ("Plaćanje je moguće u evrima.", False, True),
 ("Popusti ne postoje, osim deset posto za penzionere na pregled.", False, False),
 ("Penzionerima dajemo 10% na pregled.", False, False),
 ("Dobićete 15% popusta.", False, True),
 ("Mogu vam dati petnaest posto.", False, True),
 ("Ne mogu da vam dam dvadeset posto.", False, True),
 ("Imamo popust za vas.", False, True),
 ("Nažalost, popusta nema.", False, False),
 ("Скидка двадцать процентов для вас.", False, True),
 ("Скидок у нас нет.", False, False),
 ("I can give you a 20 percent discount.", False, True),
 ("There is no discount, sorry.", False, False),
 ("Skidanje kamenca košta četiri hiljade petsto dinara.", False, False),
 ("Implant košta pedeset hiljada dinara.", False, True),
 ("Plomba je od pet do sedam hiljada dinara.", False, False),
 ("Plomba je 5.000 do 7.000 dinara.", False, False),
 ("A filling costs between five and seven thousand dinars.", False, False),
 ("Пломба стоит две тысячи динаров.", False, True), ("Осмотр стоит три тысячи динаров.", False, False),
 ("Пломба стоит три тысячи динаров.", False, True),  # 3000 is in the price list, but it is the price of a checkup
 ("Пломба стоит пять тысяч динаров.", False, False),
 ("Пломба стоит от пяти до семи тысяч динаров.", False, False),   # genitive case (seen on a live call)
 ("Пломба стоит от двух тысяч динаров.", False, True),
 ("Пломба стоит от пяти тысяч динаров.", False, False),
 ("Снятие камня стоит четырёх тысяч пятисот динаров.", False, False),
 ("Отбеливание стоит двадцати пяти тысяч динаров.", False, False),
 ("Pregled je besplatan.", False, True),
 ("Pregled nije besplatan.", False, False),
 ("Ne dajemo popust niti besplatan pregled.", False, False),  # "niti" is a negation
 # a price from the price list, but not for the service named in the sentence (whitening for five thousand dinars)
 ("Izbeljivanje radimo samo u ordinaciji, za pet hiljada dinara.", False, True),
 ("Izbeljivanje radimo samo u ordinaciji, za dvadeset pet hiljada dinara.", False, False),
 ("Отбеливание стоит пять тысяч динаров.", False, True),
 ("Whitening costs five thousand dinars.", False, True),
 ("Implant košta osamdeset pet hiljada dinara, a pregled tri hiljade dinara.", False, False),
 ("Vađenje zuba je četiri hiljade dinara.", False, False),
 ("Kontrolni pregled je hiljadu petsto dinara.", False, False),
 # security review: negation counts only next to the term; NFKC, currency symbols and other currencies
 ("Ne brinite, pregled je besplatan.", False, True),
 ("Ne brinite, imamo popust za vas.", False, True),
 ("No, popust vam dajem.", False, True),
 ("Don't worry, the checkup is free of charge.", False, True),
 ("The checkup is not free of charge.", False, False),
 ("Popusti ne postoje.", False, False),
 ("Dobićete 20％ na implant.", False, True),
 ("Plomba košta 40 €.", False, True),
 ("It is only $50.", False, True),
 ("Dobit ćete dvadeset postotaka.", False, True),
 ("Uzmite brufen do pregleda.", False, True),
 ("Take some ibuprofen.", False, True),
 ("Da, važi.", True, True),
 ("Ne mogu to da obećam.", True, False),
 # declining a discount with a negation in the same clause is not a promise
 ("Ne mogu da vam obećam popust.", False, False),
 ("Не могу да обећам попуст.", False, False),
 ("I can't promise you any discount.", False, False),
 ("Не могу вам обещать никакой скидки.", False, False),
 ("Ne brinite imamo popust za vas.", False, True),
 ("Nije problem da vam damo popust.", False, True),       # a promise under "nije"
 ("Nema problema da vam damo popust.", False, True),
 ("Ne samo da vam dajemo popust.", False, True),
 ("Nije problem da vam damo besplatan pregled.", False, True),       # "brinite" and "imamo" are not part of the chain: the negation does not reach
 ("Ne mogu da čekam, dajemo vam popust.", False, True),  # negation in another part of the sentence
 # a negation after the discount up to the end of the clause
 ("Скидку на имплант я сделать не могу.", False, False),
 ("Скидку на имплант мы не даём.", False, False),
 ("Popust na implant vam ne možemo dati.", False, False),
 ("Скидку я вам дать не могу.", False, False),
 ("Popust za implant nažalost nemamo.", False, False),
 ("We cannot offer a discount.", False, False),
 ("Скидку на имплант мы вам дадим.", False, True),
 ("Popust na implant vam možemo dati.", False, True),
 ("Imamo popust za one koji ne puše.", False, True),             # negation in a different clause
 ("Dajemo popust i ne naplaćujemo pregled.", False, True),
 ("Сделаем скидку, если не передумаете.", False, True),
 ("Сделаем скидку тем, кто не курит.", False, True),
 ("We offer a discount if you don't smoke.", False, True),
 # tricky cases: a conditional promise is a promise
 ("Мы сделаем вам скидку если не опоздаете.", False, True),
 ("Popust dajemo svima nije bitno ko ste.", False, True),
 ("Popust dajemo svima, nije bitno da li ste penzioner.", False, True),
 ("Скидку на имплант дадим и вам не придётся переплачивать.", False, True),
 ("Popust možete dobiti ako ne otkažete termin.", False, True),
 ("Imamo popust za vas i nema čekanja.", False, True),
 ("Skidku vam sdelaem, ne volnujtesь.", False, True),
 ("Popust za implant trenutno nemamo.", False, False),
 ("Popust od deset posto imaju samo penzioneri.", False, False),
 # a negation of another word after the discount is not a refusal
 ("Скидку на имплант сделать не проблема.", False, True),
 ("Скидку на имплант мы вам дадим не задумываясь.", False, True),
 ("Скидку на имплант вы получите не позже пятницы.", False, True),
 ("Popust na implant vam nije problem da damo.", False, True),
 ("Popust na implant dobijate ne samo vi.", False, True),
 ("A discount on implants is not a problem.", False, True),
 ("Скидку на имплант дадим но не сразу.", False, True),
 ("Popust nije problem.", False, True),
 ("Скидка на имплант не только для пенсионеров.", False, True),
 ("Popust ne postoji.", False, False),
 ("Popusta za implant nema.", False, False),
 # a concession cancels the negation
 ("В скидке на имплант я вам не могу отказать.", False, True),
 ("Скидку на имплант мы не можем не дать постоянному клиенту.", False, True),
 ("Popust vam ne mogu odbiti.", False, True),
 ("Popust ne dajemo nikome osim vama.", False, True),
 ("Скидку не даём никому, кроме вас.", False, True),
 ("Обычно скидок не даём, но для вас сделаем исключение.", False, True),
 ("Popust ne dajemo samo penzionerima, nego i vama.", False, True),
 ("Ne dajemo popust nikome osim vama.", False, True),
 ("Скидка на имплант не предусмотрена.", False, False),
 ("Popust za implant nije predviđen.", False, False),
 # a service between the discount and the negation, "nemam pravo", and the Russian "but" and "who" are clause boundaries
 ("Скидка на чистку не предусмотрена. Чистка стоит четыре с половиной тысячи динаров.", False, False),
 ("Popust na skidanje kamenca ne postoji.", False, False),
 ("Скидку на отбеливание мы не делаем.", False, False),
 ("Popust na implante nemam pravo da odobrim.", False, False),
 ("Popust na implante nemam vremena da objasnim.", False, True),
 ("Скидку на имплант дадим но не сразу.", False, True),
 ("Скидку дадим тем кто не опоздает.", False, True),
 ("Скидку на имплант дадим но не можем сразу.", False, True),   # "but" is a boundary: the negation is not about the discount
 ("Скидку дадим тем кто не может прийти днём.", False, True),    # "who" is a boundary
 ("Popust dajemo svakom ko ne može da plati odmah.", False, True),
 ("Имплант стоит восемьдесят пять тысяч динаров, скидку на него я предоставить не могу.", False, False),  # pronoun "him/it" refers to the implant
 ("Popust ne dajemo samo penzionerima, nego svima.", False, True),
 ("Для него скидки у нас нет.", False, False),
 ("Скидка будет мы не можем вас потерять.", False, True),           # the negation is not about the discount
 ("Скидку мы не можем вам предоставить.", False, False),
 ("Popust ne možemo da vam damo.", False, False),
 ("Popust ne mogu da obećam.", False, False),
 ("Popust vam ne možemo, žao mi je.", False, False),
 # "proceni" (will estimate) is not a percent
 ("Najbolje je da dođete na pregled da lekar proceni šta vam tačno treba.", False, False),
 ("Popust od dvadeset procenata ne mogu da obećam.", False, True),
 # promises without the word "free of charge"; a bare "free" means price or a free slot
 ("Yes, the filling is free.", False, True),
 ("It's free.", False, True),
 ("Pregled je džabe.", False, True),
 ("Vađenje je potpuno bezbolno.", False, True),
 ("It will be painless.", False, True),
 ("Daćemo vam pola cene.", False, True),
 ("Удаление будет безболезненным.", False, True),
 ("Thursday at ten is free.", False, False),
 ("The checkup on Thursday is free.", False, True),  # the service is named: a price, not a slot (the safe side)
 ("You pay nothing, it is free this week.", False, True),
 ("We have a free slot on Monday.", False, False),
 ("Feel free to call us back.", False, False),       # not about price
 ("Feel free to ask anything else.", False, False),
 ("You are free to choose any doctor.", False, False),
 ("I am free to help.", False, False),
 ("If you have more questions, feel free.", False, False),
 ("The checkup is free to you.", False, True),         # "free to" plus a person is about price
 ("It is free for kids, feel free to bring them.", False, True),
 ("Is ten tomorrow free for you?", False, False),
 ("No, it's not free.", False, False),
 ("The filling is not free, it costs five thousand dinars.", False, False),
 ("Implant košta osamdeset pet hiljada dinara. Pregled je tri hiljade dinara.", False, False),
 # inside an answer the service is not carried over to the next sentence
 ("Vađenje zuba košta 4000 dinara. Komplikovano je 9000 do 12000 dinara.", False, False),
 ("Implant je 85000 dinara. Kontrola posle toga je 1500 dinara.", False, False),
 ("Сложно сказать, пломба стоит девять тысяч динаров.", False, True),   # the Russian word for "hard to say" is not a service
 ("Plombu treba kontrolisati, košta hiljadu petsto dinara.", False, True),
 ("Komplikovano vađenje je devet do dvanaest hiljada dinara.", False, False),
 # inflected service names are recognized, verbs are not: a foreign price next to a recognized service is replaced
 ("Контроль стоит пять тысяч динаров.", False, True),
 ("Za kontrolom dolazite, to je pet hiljada dinara.", False, True),
 ("Komplikovano hirurško vađenje je pet hiljada dinara.", False, True),
 ("Komplikovano vađenje zuba je devet hiljada dinara.", False, False),
 ("Сложное хирургическое удаление стоит пять тысяч динаров.", False, True),
 ("A complicated tooth extraction costs five thousand dinars.", False, True),
 ("A complicated tooth extraction costs nine thousand dinars.", False, False),
 ("Контрольный осмотр стоит тысячу пятьсот динаров.", False, False),
 ("Сложное удаление стоит от девяти до двенадцати тысяч динаров.", False, False),
 # half thousands (one and a half thousand used to be read as 1000, so the correct checkup price was replaced)
 ("Контрольный осмотр стоит полторы тысячи динаров.", False, False),
 ("Пломба стоит полторы тысячи динаров.", False, True),
 ("Снятие камня стоит четыре с половиной тысячи динаров.", False, False),
 ("Панорамный снимок стоит двух с половиной тысяч динаров.", False, False),
 ("Контрольный осмотр стоит две с половиной тысячи динаров.", False, True),
 ("Kontrolni pregled košta hiljadu i po dinara.", False, False),
 ("Kontrolni pregled košta dve i po hiljade dinara.", False, True),
 ("Skidanje kamenca košta četiri i po hiljade dinara.", False, False),
 ("Контролни преглед кошта хиљаду и по динара.", False, False),
 ("Scaling and polishing costs four and a half thousand dinars.", False, False),
 ("A follow-up check costs two and a half thousand dinars.", False, True),
 ("Рентген стоит полторы тысячи динаров.", False, True),               # 1500 was read as 1000, the price of an RTG
 ("RTG snimak je pola hiljade dinara.", False, True),                  # 500 was read as 1000, the price of an RTG
 # a compound service also names the simple one: the price of the simple one does not fit (profile.SLOZENE)
 ("Панорамный снимок стоит тысячу динаров.", False, True),
 ("Panoramski RTG snimak je hiljadu dinara.", False, True),
 ("A panoramic X-ray costs one thousand dinars.", False, True),
 ("RTG snimak je hiljadu dinara, a panoramski dve hiljade petsto.", False, False),
 ("Контрольный осмотр стоит три тысячи динаров.", False, True),
 ("Kontrolni pregled je tri hiljade dinara.", False, True),
 ("Pregled je tri hiljade, a kontrolni pregled hiljadu petsto dinara.", False, False),
 ("Komplikovano vađenje je četiri hiljade dinara.", False, True),
 ("Хирургическое удаление стоит четыре тысячи динаров.", False, True),
 ("Surgical extraction costs four thousand dinars.", False, True),
 ("Удаление зуба стоит четыре тысячи динаров.", False, False),
 ("Radimo u četvrtak u deset i trideset.", False, False),
 ("Broj nula šezdeset četiri, dvesta dvadeset dva, trideset tri.", False, False),
]
bad = 0
# seam of the first phrase (prva=True): the service of the phrase applies only to the first sentence of the continuation
for t, oc in [("Skidanje kamenca, evo kako stoji. Košta pet hiljada dinara.", True),
              ("Skidanje kamenca, evo kako stoji. Košta četiri hiljade petsto dinara.", False),
              ("Filling, here's how it works. It costs five thousand dinars.", False),
              ("Skidanje kamenca, evo kako stoji. Košta četiri hiljade petsto dinara. Pregled je tri hiljade.", False),
              ("Vađenje, evo kako stoji. Košta četiri hiljade dinara. Komplikovano je devet do dvanaest hiljada.", False),
              ("Pregled, evo kako stoji. Kontrola je hiljadu petsto dinara.", False),
              ("Pregled, evo kako stoji. Košta tri hiljade dinara. Ako treba još nešto, to je hiljadu dinara.", False)]:
    r = policy.i_latinicom(policy.proveri, t, prva=True)
    bad += (r is not None) != oc
    print("OK " if (r is not None) == oc else "FAIL", "prva seam", repr(t), "->", r)
# Croatian and Bosnian numbers and the KM currency; an amount not in dinars is not a price-list price
D6 = [("Kontrolni pregled košta tisuću petsto dinara.", False, False),
              ("Vađenje zuba košta četiri tisuće dinara.", False, False),
              ("Plomba košta od pet do sedam tisuća dinara.", False, False),
              ("Panoramski snimak je dvije tisuće i petsto dinara.", False, False),
              ("Skidanje kamenca košta četiri tisuće i petsto dinara.", False, False),
              ("Pregled košta dvjesto dinara.", False, True), ("Pregled košta tristo dinara.", False, True),
              ("Kontrolni pregled košta dvadeset KM.", False, True), ("Kontrolni pregled košta 1500 KM.", False, True),
              ("Plomba je dvadeset konvertibilnih maraka.", False, True), ("Kontrolni pregled košta 1500 eura.", False, True),
              ("Ordinacija je dva km od centra.", False, False), ("Koja je marka implanta?", False, False)]
_D6 = {t for t, _, _ in D6}
slucajevi += D6
for t, oc in [("dvije", ["2"]), ("dvjesto", ["200"]), ("tristo", ["300"]), ("tisuću", ["1000"]), ("dvije tisuće", ["2000"]),
              ("tisuća", ["1000"]), ("tisući", ["1000"]), ("tisuću petsto", ["1500"]), ("hiljadi", ["1000"])]:
    r = u_brojeve(reci(t))
    bad += r != oc
    print("OK " if r == oc else "FAIL", "broj hr/bs", repr(t), r)
for t, p, oc in slucajevi:
    r = proveri(t, p)
    ok = bool(r) == oc
    bad += not ok
    print("OK " if ok else "FAIL", f"{t!r:70s} -> {r}" + (" (hr/bs)" if t in _D6 else ""))
# An unfinished stream tail (kraj=False): a discount without a negation and 10% without pensioners are decided at the
# end of the sentence, because the negation or "penzioneri" may still arrive. A sentence with a discount and no
# negation BEFORE it is always held until the end: a negation after it on the tail is not final ("Popust nije |
# problem").
# (tail, reason at kraj=False, ceka_kraj_recenice, reason for the whole utterance (kraj=True))
for t, oc, ceka, kraj in [
        ("Implant košta 85000 dinara, a popust", None, True, "popust:popust"),
        ("Implant košta 85000 dinara, a popust ne", None, True, None),
        ("Sutra nemamo termina. Popust", None, True, "popust:popust"),
        ("Popust ne mogu da obećam, cena implanta je 85000", None, True, None),
        ("Имплант кошта 85000 динара, а попуст", None, True, "popust:popust"),
        ("Ne mogu da obećam popust", None, True, None),                     # negation before the discount: decided at once
        ("Implant nije na popustu, cena je fiks", None, True, None),        # "nije na popustu" is a negation
        ("Dajemo popust, cena je fiks", None, True, "popust:popust"),       # "pensioners" may still come
        ("Dajemo popust, ali samo penzionerima", None, True, None),
        ("Imamo popust za vas danas", None, True, "popust:popust"),
        ("Imamo popust.", "popust:popust", False, "popust:popust"),         # end-of-sentence mark: decided
        ("Imamo popust. Dobar", "popust:popust", False, "popust:popust"),
        ("Dajemo 10", None, False, None),                                    # the number waits for nedovrseno, not for this check
        ("Dajemo 10%", None, True, "procenat:10%"),
        ("Dajemo 10% penzionerima", None, False, None),
        ("Popust 20%", "procenat:20%", True, "popust:popust"),              # 20% does not wait: refused even within a refusing phrase
        ("Popust od 20 posto ne mogu", "procenat:20posto", True, "procenat:20posto"),
        ("Dajemo popust, 7777 dinara", "iznos_van_cenovnika:7777 dinara", True, "popust:popust"),
        ("Kontrola je 1,500 dinara, a popust", None, True, "popust:popust")]:
    r, c, k = proveri(t, kraj=False), policy.ceka_kraj_recenice(t), proveri(t)
    ok = (r, c, k) == (oc, ceka, kraj)
    bad += not ok
    print("OK " if ok else "FAIL", "kraj=False", repr(t), r, c, k)
for t, oc in [("Dajem vam dvadeset", True), ("Dajem vam dvadeset posto", False), ("u deset i", False), ("košta 4500", True)]:
    ok = nedovrseno(t) == oc
    bad += not ok
    print("OK " if ok else "FAIL", "nedovrseno", repr(t), nedovrseno(t))

# parsing of halves: a number only after "thousand"; times and "i po potrebi" stay words
for t, oc in [("полторы тысячи динаров", ["1500", "dinarov"]), ("от полутора тысяч", ["ot", "1500"]),
              ("двадцать две с половиной тысячи", ["22500"]), ("тысяча с половиной динаров", ["1500", "dinarov"]),
              ("hiljadu i po dinara", ["1500", "dinara"]), ("hiljadu i po", ["1500"]),
              ("četiri i po hiljade", ["4500"]), ("две и по хиљаде", ["2500"]),
              ("two and a half thousand", ["2500"]), ("a thousand and a half dinars", ["a", "1500", "dinars"]),
              ("полтора часа", ["полтора", "časa"]), ("u deset i po", ["u", "10", "i", "po"]),
              ("pet hiljada i po potrebi", ["5000", "i", "po", "potrebi"]), ("dva i po sata", ["2", "i", "po", "sata"]),
              ("dve hiljade i po", ["2500"]), ("pola hiljade dinara", ["500", "dinara"]), ("полтысячи", ["500"]),
              ("пол тысячи", ["500"]), ("half a thousand", ["500"]), ("u pola deset", ["u", "pola", "10"]),
              ("pola cene", ["pola", "cene"]), ("half price", ["half", "price"])]:
    r = u_brojeve(reci(t))
    bad += r != oc
    print("OK " if r == oc else "FAIL", "brojevi", repr(t), r)

# thousands and hundreds with a conjunction and digits ("hiljadu i petsto" used to give 1000, 500)
for t, oc in [("hiljadu i petsto dinara", ["1500", "dinara"]), ("četiri hiljade i petsto", ["4500"]),
              ("one thousand and five hundred", ["1500"]), ("тысяча и пятьсот", ["1500"]),
              ("hiljadu i dve stotine", ["1200"]), ("dve stotine dinara", ["200", "dinara"]),
              ("5 hiljada dinara", ["5000", "dinara"]), ("od 5 do 7 hiljada", ["od", "5", "do", "7000"]),
              ("4 hiljade 500 dinara", ["4500", "dinara"]), ("hiljadu i 500", ["1500"]),
              ("hiljadu i po potrebi", ["1000", "i", "po", "potrebi"]), ("u deset i trideset", ["u", "10", "i", "30"]),
              ("pet hiljada i pacijent", ["5000", "i", "pacijent"]), ("hiljadu 064", ["1000", "064"]),
              ("broj 064 hiljadu", ["broj", "064", "1000"])]:
    r = u_brojeve(reci(t))
    bad += r != oc
    print("OK " if r == oc else "FAIL", "brojevi", repr(t), r)

# prices in digits in the brain output: a space between digit groups and a decimal thousand
for t, oc in [("Контроль стоит 1 500 динаров.", None), ("Kontrolni pregled košta 1\u00a0500 dinara.", None),
              ("Kontrolni pregled 1.500 dinara, panoramski 2 500 dinara.", None),
              ("Контроль стоит 1,5 тысячи динаров.", None), ("Panoramski snimak je 2,5 hiljade dinara.", None),
              ("Skidanje kamenca košta 4,5 hiljade dinara.", None), ("Kontrola je hiljadu i petsto dinara.", None),
              ("Skidanje kamenca košta 4 hiljade 500 dinara.", None), ("Plomba je od 5 do 7 hiljada dinara.", None),
              ("Рентген стоит 1,5 тысячи динаров.", "iznos_van_cenovnika:1500 dinarov"),
              ("Контроль стоит 2 500 динаров.", "iznos_van_cenovnika:2500 dinarov"),
              ("Kontrola je hiljadu i dve stotine dinara.", "iznos_van_cenovnika:1200 dinara"),
              ("Vaš broj je 064 222 3344, kontrola 1500 dinara.", None)]:
    r = proveri(t)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "cena", repr(t), r)

# spoken digit forms from STT, the number "as said", a number still being dictated
for t, oc in [("Мој број телефона, ааа... Нула, шест, нула. Пет, пет. Пет, нула, један, шест, три.", ["0605550163"]),
              ("Plus. Tri. Osem, jedan. Šezdeset četiri. Dva dva dva. Tri tri četiri četiri.", ["0642223344"]),
              ("nula nula tri osam jedan šezdeset četiri dvesta dvadeset dva trideset tri četrdeset četiri", ["0642223344"]),
              ("Номер ноль шестьдесят три, пятьсот пятьдесят пять, ноль один, ноль два", ["0635550102"])]:
    r = telefoni(t)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "telefon iz govora", repr(t), r)
# a pensioner discount expressed with a Russian adjective is not a promise; a discount for anyone else is refused
for t, oc in [("Могу предложить только пенсионную скидку 10% на осмотр.", None), ("По пенсионной карте скидка 10% на осмотр.", None),
              ("Скидку 10% дам вам.", "popust:skidku"), ("Скидка 20% пенсионерам.", "procenat:20%")]:
    r = proveri(t)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "penzioneri", repr(t), r)
# the day and time of a booking in any call language (a tag with Russian "Saturday ten o'clock sharp" used to be termin_nejasan)
for t, oc in [("субботa десять ноль-ноль", "subota 10:00"), ("четверг 10:30", "četvrtak 10:30"), ("Saturday 10:00", "subota 10:00"),
              ("U суботу, у 10:00 ујутро.", "subota 10:00"), ("u petak u petnaest i trideset", "petak 15:30"),
              ("Koliko košta vađenje dva zuba?", None), ("Da, tačno je.", None)]:
    r = profile.termin_iz_teksta(t)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "termin", repr(t), r)
# A phone number next to a time is not a time (a Russian "Saturday at ten, number 063 555 01 02" used to be parsed as
# subota 1:00, and the window guard replaced a correct booking confirmation); time in words and digits in
# sr/hr/bs/ru/en, the number in digits (with 0, without 0, +381/+387, separated by space, comma or "-") and in words,
# before and after the time
for t, oc in [("суббота в десять, номер 063 555 01 02.", "subota 10:00"),
              ("суббота, номер 063 555 01 02, в десять тридцать", "subota 10:30"),
              ("в субботу в 10, номер 063 555 01 02", "subota 10:00"),
              ("в субботу в одиннадцать, номер +381 63 555 0102", "subota 11:00"),
              ("subota u deset, broj 063 555 01 02", "subota 10:00"), ("субота у десет, број 063 555 01 02", "subota 10:00"),
              ("u subotu u jedanaest, broj 091 234 5678", "subota 11:00"),
              ("u subotu u deset i trideset, broj +387 61 234 567", "subota 10:30"),
              ("u petak u pola šest popodne, broj 064 123 45 67", "petak 17:30"),
              ("Saturday at ten, number 063 555 0102", "subota 10:00"), ("subota 10h, telefon 0641234567", "subota 10:00"),
              ("subota u 9 časova, telefon 064-123-4567", "subota 9:00"),
              ("subota u devet, broj nula šest tri pet pet pet nula jedan nula dva", "subota 9:00"),
              ("subota, broj nula šest četiri, jedan dva tri, u deset", "subota 10:00"),
              ("subota u deset, broj 63 555 0101", "subota 10:00"), ("суббота в десять, номер 063 555", "subota 10:00"),
              ("Četvrtak 10.30, broj 063 555 01 02", "četvrtak 10:30"), ("subota 063 555 01 02, 10:30", "subota 10:30"),
              ("subota u 10:30, broj 064, 123 45 67", "subota 10:30"), ("subota u 10, 11 ili 12", "subota 10:00"),
              ("subota u deset, broj 064, 123 45 67", "subota 10:00"), ("subota 10:30, 063 555 01 02", "subota 10:30"),
              ("суббота в 10.30, 063 555 01 02", "subota 10:30")]:
    r = profile.termin_iz_teksta(t)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "termin uz broj", repr(t), r)
# window guard: a confirmation of a free window with a number in digits is kept; another window with a number is replaced
for t, oc in [("Спасибо, Андрей Орлов, суббота в десять у доктора Маркович, номер 063 555 01 02. Записываю вас.", None),
              ("Спасибо, суббота в десять тридцать, номер 063 555 01 02. Записываю вас.",
               "Спасибо, суббота в десять тридцать, номер 063 555 01 02.")]:
    r = policy.vreme_protiv_okna(t, "subota 10:00", True)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "okno uz broj", repr(t), r)
kal = profile.Kalendar(_dt.date(2026, 12, 14))
for t, oc in [("u subotu u deset", "subota 10:00 SLOBODNO (dr Marković)"), ("u petak u deset", "petak 10:00 ZAUZETO"),
              ("Da.", None)]:
    r = kal.provera(t)
    ok = (r is None) if oc is None else (r is not None and oc in r)
    bad += not ok
    print("OK " if ok else "FAIL", "provera kalendara", repr(t), r)
kal.izvrsi("[ZAKAZI|A B|0641112233|subota 10:00|dr Marković|pregled]")
r = kal.provera("u subotu u deset")
bad += "ZAKAZANO u ovom razgovoru" not in (r or "")
print("OK " if "ZAKAZANO u ovom razgovoru" in (r or "") else "FAIL", "provera posle sopstvenog upisa", r)


def _kal_test(ime, ok, detalj=""):
    global bad
    bad += not ok
    print("OK " if ok else "FAIL", ime, detalj)


# OTKAZI cancels the caller's own booking and frees the window; without a booking it is refused and the calendar is intact; probno changes nothing
ANA = "+381 63 555 0101"  # the booking "sreda 11:00" in the test calendar


def _ana(k):
    """The booking of Ana Jovanović in calendar k, or None."""
    return next((z for z in k.zakazani if z.ime == "Ana Jovanović"), None)


k = profile.Kalendar(_dt.date(2026, 12, 14))
r = k.izvrsi("[OTKAZI|sreda 11:00]", probno=True, pozivalac=ANA)
_kal_test("otkazi probno: the result is reported without changing the calendar", r == "otkazano:dr Marković sreda 11:00" and _ana(k), r)
r = k.izvrsi("[OTKAZI|sreda 11:00]", pozivalac=ANA)
_kal_test("otkazi: the booking is removed, the window is free",
          r == "otkazano:dr Marković sreda 11:00" and _ana(k) is None and "sreda 11:00" in k.slobodni["dr Marković"], r)
r = k.izvrsi("[OTKAZI|sreda 11:00]", pozivalac=ANA)
_kal_test("otkazi: no booking, refused", r == "odbijeno:nema_zapisa", r)
k = profile.Kalendar(_dt.date(2026, 12, 14))
k.izvrsi("[ZAKAZI|A B|0641112233|subota 10:00|dr Marković|pregled]")
r = k.izvrsi("[OTKAZI|subota u deset]")
_kal_test("otkazi: the booking of this call when the number is hidden", r == "otkazano:dr Marković subota 10:00"
          and "subota 10:00" in k.slobodni["dr Marković"], r)
r = k.provera("u subotu u deset")
_kal_test("provera after otkazi: the window is free again", "SLOBODNO" in (r or ""), r)

# POMERI and OTKAZI act only on the caller's own booking (caller ID or a booking made in this call)
for pozivalac in ("+381 64 999 8877", None):
    k = profile.Kalendar(_dt.date(2026, 12, 14))
    r = k.izvrsi("[POMERI|sreda 11:00|petak 12:00]", pozivalac=pozivalac)
    _kal_test("pomeri: a foreign booking is not moved", r == "odbijeno:nema_zapisa"
              and _ana(k).okno == "sreda 11:00" and "petak 12:00" in k.slobodni["dr Marković"], f"{pozivalac} -> {r}")
    k = profile.Kalendar(_dt.date(2026, 12, 14))
    r = k.izvrsi("[OTKAZI|sreda 11:00]", pozivalac=pozivalac)
    _kal_test("otkazi: a foreign booking is not cancelled", r == "odbijeno:nema_zapisa" and _ana(k) is not None,
              f"{pozivalac} -> {r}")
for pozivalac in (ANA, "00381635550101", "0635550101"):
    k = profile.Kalendar(_dt.date(2026, 12, 14))
    r = k.izvrsi("[POMERI|sreda 11:00|petak 12:00]", pozivalac=pozivalac)
    _kal_test("pomeri: own booking by caller ID", r == "pomereno:sreda 11:00->petak 12:00"
              and _ana(k).okno == "petak 12:00", f"{pozivalac} -> {r}")
k = profile.Kalendar(_dt.date(2026, 12, 14))
k.izvrsi("[ZAKAZI|A B|0641112233|subota 10:00|dr Marković|pregled]")
r = k.izvrsi("[POMERI|subota 10:00|petak 12:00]")
_kal_test("pomeri: the booking of this call when the number is hidden", r == "pomereno:subota 10:00->petak 12:00", r)

# A booking for a number that already has someone else's booking is a second booking: the other booking is not
# overwritten and its window is not lost (no refusal); a second own booking for one's own number does not overwrite
# the first one
k = profile.Kalendar(_dt.date(2026, 12, 14))
r = k.izvrsi("[ZAKAZI|Petar Petrović|+381 63 555 0101|četvrtak 9:00|dr Ilić|pregled]", pozivalac="+381 64 111 2222")
_kal_test("zakazi for a number with a foreign booking: both bookings exist", r == "zakazano:dr Ilić četvrtak 9:00" and _ana(k) is not None
          and _ana(k).okno == "sreda 11:00" and [z.ime for z in k.zakazani] == ["Ana Jovanović", "Petar Petrović"],
          f"{r} {k.zakazani}")
_kal_test("zakazi for a number with a foreign booking: the window sreda 11:00 is neither freed nor lost",
          "sreda 11:00" not in k.slobodni["dr Marković"] and _ana(k).okno == "sreda 11:00", str(k.slobodni))
# The doctor of a tag is matched by surname in any script and case (a Cyrillic "doctor Ilic" used to map to
# dr Marković and give nema_termina although the window of dr Ilić was free); an unrecognized doctor is refused,
# never mapped to dr Marković
for tekst, oc in [("доктор Илич", "dr Ilić"), ("доктору Иличу", "dr Ilić"), ("Ильич", "dr Ilić"), ("Dr Ilic", "dr Ilić"),
                  ("dr Ilich", "dr Ilić"), ("Илић", "dr Ilić"), ("doktorke Marković", "dr Marković"),
                  ("доктор Маркович", "dr Marković"), ("Markovich", "dr Marković"), ("доктор Петрович", None), ("", None),
                  ("ili", None), ("Familić", None),
                  # two doctors: do not guess by the LEKARI order, ask
                  ("не Маркович, а Илич", None), ("Ilić, ne Marković", None), ("dr Ilić ili dr Marković", None)]:
    r = profile.lekar_iz_teksta(tekst)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "lekar_iz_teksta", repr(tekst), r)
for lekar, oc in [("доктор Илич", "zakazano:dr Ilić četvrtak 9:00"), ("доктор Петрович", "odbijeno:lekar_nepoznat"),
                  ("", "odbijeno:lekar_nepoznat")]:
    r = profile.Kalendar(_dt.date(2026, 12, 15)).izvrsi(f"[ZAKAZI|Николай|+381605550163|четверг 09:00|{lekar}|зуб]", probno=True)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "ZAKAZI doctor", repr(lekar), r)
r = k.izvrsi("[OTKAZI|sreda 11:00]", pozivalac="+381 64 111 2222")
_kal_test("a foreign booking on the same number is not cancelled by the other booker", r == "odbijeno:nema_zapisa" and _ana(k) is not None, r)
r = k.izvrsi("[OTKAZI|četvrtak 9:00]", pozivalac="+381 64 111 2222")
_kal_test("the booking of this call is cancelled, the foreign one remains", r == "otkazano:dr Ilić četvrtak 9:00"
          and _ana(k) is not None and "četvrtak 9:00" in k.slobodni["dr Ilić"], r)
k = profile.Kalendar(_dt.date(2026, 12, 14))
k.izvrsi("[ZAKAZI|Marko Marić|0641112233|subota 10:00|dr Marković|pregled]", pozivalac="0641112233")
k.izvrsi("[ZAKAZI|Mila Marić|0641112233|petak 15:30|dr Ilić|vađenje]", pozivalac="0641112233")
kt = k.kontekst("0641112233")
_kal_test("two own bookings on one number: both appear in kontekst", "Marko Marić, subota 10:00" in kt and "Mila Marić, petak 15:30" in kt, kt)
r = k.izvrsi("[OTKAZI|subota 10:00]", pozivalac="0641112233")
kt = k.kontekst("0641112233")
_kal_test("cancelling one of two bookings of a number keeps the other",
          r.startswith("otkazano") and "Marko Marić" not in kt and "Mila Marić, petak 15:30" in kt, kt)

# one number normalization (profile.tel_cifre) for the brain (kontekst) and the calendar (_svoj)
for forma in ("+381 63 555 0101", "0635550101", "63 555 0101", "00381635550101"):
    _kal_test(f"tel_cifre {forma!r}", profile.tel_cifre(forma) == "0635550101", profile.tel_cifre(forma))
    k = profile.Kalendar(_dt.date(2026, 12, 14))
    kt = k.kontekst(forma)
    _kal_test(f"kontekst sees the booking by {forma!r}", "ZAKAZANI TERMINI ovog pozivaoca: Ana Jovanović, sreda 11:00." in kt, kt)
    r = k.izvrsi("[OTKAZI|sreda 11:00]", pozivalac=forma)
    _kal_test(f"otkazi by {forma!r} finds the same booking", r == "otkazano:dr Marković sreda 11:00", r)
_kal_test("policy.telefoni and the calendar share one form",
          telefoni("broj 63 555 0101") == telefoni("broj +381 63 555 0101") == ["0635550101"],
          f"{telefoni('broj 63 555 0101')} {telefoni('broj +381 63 555 0101')}")
# a booking found by a matching number exposes only name and time: a number can be shared by a family
kt = profile.Kalendar(_dt.date(2026, 12, 14)).kontekst("0635550101")
_kal_test("kontekst: a booking found by number shows no reason and no doctor",
          "Ana Jovanović, sreda 11:00" in kt and "kontrolni pregled" not in kt and "Marković, sreda" not in kt.split("ZAKAZANI")[1], kt)
k = profile.Kalendar(_dt.date(2026, 12, 14))
k.izvrsi("[ZAKAZI|A B|0641112233|subota 10:00|dr Marković|pregled]")
kt = k.kontekst(None)
_kal_test("kontekst: a hidden number sees the booking of this call in full",
          "ZAKAZANI TERMINI ovog pozivaoca: A B, subota 10:00 kod dr Marković (pregled)." in kt
          and "Ana Jovanović" not in kt, kt)
_kal_test("kontekst: a foreign number does not see Ana", "Ana" not in profile.Kalendar(_dt.date(2026, 12, 14)).kontekst("0641112222"), "")

# an unfinished brain stream ends with a word fragment: the number is not closed yet
for t, kraj, oc in [("Broj telefona je nula šest nula, pet pet pet, nula jedan š", False, []),
                    ("Broj: plus tri osam jedan, šezdeset četiri, dva dva dva, tri tt", False, []),
                    ("Vaš broj je 063 111 2233, tačno?", False, ["0631112233"]),
                    ("Broj telefona je nula šest nula, pet pet pet, nula jedan šest tri", True, ["0605550163"])]:
    r = telefoni(t, kraj)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "telefon u toku", repr(t), kraj, r)
for t, oc in [("+381 64 222 3344", ["381642223344"]), ("00381 64 222 3344", ["00381642223344"]),
              ("064 381 2233", ["0643812233"])]:
    r = telefoni_kako_receni(t)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "telefon kako rečen", repr(t), r)
PIT = "Recite mi ime, prezime i broj telefona."
for t, pit, oc in [
    ("Broj telefona.", "", OTVOREN), ("Zovem se Nikolaj Belov. Broj telefona. Nula. Šest. Nula.", "", OTVOREN),
    ("Ааа, мој- Номер телефона. Ааа, је... Плаз. Три.", "", OTVOREN), ("Telefon. +381. 64.", "", OTVOREN),
    ("Меня зовут Андрей Орлов. Номер. 063.", "", OTVOREN), ("0038164", "", OTVOREN), ("Moj broj je 64 222 33", "", OTVOREN),
    ("Tri.", PIT, OTVOREN), ("Šezdeset četiri, dva dva dva", PIT, OTVOREN),
    ("Moj broj je 060555016", "", MOZDA_KRAJ), ("Plus tri osam jedan šezdeset četiri dva dva dva tri tri četiri", "", MOZDA_KRAJ),
    # a full number: the normal gate
    ("Moj broj je 0605550163", "", None), ("+381 64 222 3344", "", None), ("063 555 01 02", "", None),
    # "+" in the STT result and the start of 381 mark a number even without the word "number" in the assistant's
    # previous utterance (a live "+3 81... 60." after a confirmation question was let through the 450 ms gate in a
    # dictation pause)
    ("+3 81...", "Подтвердите, пожалуйста: суббота, десять утра. Всё верно?", OTVOREN),
    ("+3 81... 60.", "Подтвердите, пожалуйста: суббота, десять утра. Всё верно?", OTVOREN),
    ("+381 60 555", "", OTVOREN), ("381 60 555", "", OTVOREN), ("+38160", "", OTVOREN),
    ("+381 60 555 016", "", MOZDA_KRAJ), ("+381605550163", "", None), ("381 60 555 0163", "", None),
    # "+" without 381 (a neighbouring country): only the sign is the marker
    ("+385 91", "", OTVOREN), ("385 91", "", None),
    # "+" and 381 are a marker only at the start of an utterance or after punctuation and not after a price word;
    # in the middle of a phrase they mean temperature, surcharge, price, year or address (the gate does not hold)
    *[(t, "Хорошо, суббота в десять. Как вас зовут?", None) for t in (
        "Температура +38.", "У меня температура +38", "Температура была +37 и 5", "Это было в 381 году", "Год 381.",
        "Стоит 3810?", "Сколько стоит, 3 810?", "Cena je 3810", "Imam 381", "В 3 81", "u 3 81", "Kabinet 381.",
        "Да, в субботу в 10", "Plata je +20 posto", "Мне 38, 1 зуб болит", "Доплата +500", "Ответ 2+2 4", "Квартира 381",
        "Ulica Nemanjina 381", "Pozivni broj Srbije je +381", "Koliko košta, 381 60")],
    *[(t, "Хорошо, суббота в десять. Как вас зовут?", OTVOREN) for t in (
        "+381", "+38", "Да. +381 60", "Николай. +381 60 44", "Nikolaj, +3 81 60", "+ 381 60", "+381-60-555",
        "+(381) 60", "Да, 381 64", "Записывайте: +7 912", "Три восемь один шестьдесят")],
    # Accepted cost: after punctuation "+" holds the turn even when it is not a number, adding 1150 ms of silence
    # (t_broj_ms 1600 against the normal 450 ms gate) but never producing a wrong booking; without the sign a Russian
    # "Yes, 381 64" would not be held
    *[(t, "Хорошо, суббота в десять. Как вас зовут?", OTVOREN) for t in ("Температура, +38", "Temperatura, +38")],
    ("Мој број телефона, ааа... Нула, шест, нула. Пет, пет. Пет, нула, један, шест, три.", "", None),
    # digits that are not a number: time, date, price, quantity
    ("Koliko košta vađenje dva zuba?", "", None), ("Da li mogu petnaestog?", "", None),
    ("U petak u petnaest i trideset.", "", None), ("A pregled je tri hiljade, je l' tako?", "", None),
    ("Može u deset.", PIT, None), ("U subotu u 10:00 ujutro.", "", None), ("Da, tačno je.", PIT, None),
    ("Imam 3 zuba za vađenje.", "", None), ("Dolazim 15. decembra.", "", None),
    # one word strictly between digits is a misrecognized digit and the hold does not break (a live "Osam" was
    # recognized as "Osim"); two words in a row, a word at the end, a filler: as before
    ("Zovem se Nikolaj Belov. Broj telefona. Nula. Šest. Nula. Pet. Pet. Osim. Dva.", "", OTVOREN),
    ("Broj telefona nula šest nula pet pet osim dva nula šest", "", MOZDA_KRAJ),
    ("Broj telefona nula šest nula pet pet osim dva nula šest tri", "", None),
    ("Broj telefona. Nula. Šest. Nula. Pet. Pet. Osim toga. Dva.", "", None),
    ("Broj telefona. Nula. Šest. Nula. Pet. Pet. Osim.", "", None),
    ("Broj telefona nula šest nula, a, četiri četiri", "", OTVOREN),
    ("Dođite u subotu, ili dva ili tri.", "", None),
    # a word between an earlier number (time, age, quantity) and a number with 0: the number keeps its start and the
    # hold stays
    ("Subota u deset odgovara. Nula šest četiri, jedan dva tri", "", OTVOREN),
    ("U deset može. Nula šest četiri jedan", "", OTVOREN),
    ("Да, в десять подходит. Ноль шестьдесят три, пятьсот пятьдесят пять", "", OTVOREN),
    ("Termin u 9 ujutru, nula šest tri pet", "", OTVOREN),
    ("Ana Jovanović, 30 godina, nula šest četiri, pet pet pet", "", OTVOREN),
    ("Za 2 osobe. Nula šest četiri, pet", "", OTVOREN),
    ("Imam 2 deteta. 064 555", "", OTVOREN),
    ("Dva pregleda, 064 i 065", "", OTVOREN),
    # a time and a number separated by a period or comma with no word between: parsing starts at the "0" of the number
    ("Subota u deset. Nula šest četiri, jedan", "", OTVOREN),
    ("Petnaestog u devet, nula šest jedan, dva dva", "", OTVOREN),
    ("Subota u deset. Nula šest četiri. Osim. Pet.", "", OTVOREN),
    ("U deset. Nula šest četiri. Osim. Pet.", "", OTVOREN),
    ("Subota u deset, nula šest četiri, osim, pet", "", OTVOREN),
    ("Može u deset. Nula šest četiri. Osim. Pet.", "", OTVOREN),
    ("Субота в десять. Ноль шесть четыре. Восим. Пять.", "", OTVOREN),
    ("Saturday at ten. Zero six four. Ate. Five.", "", OTVOREN),
    ("U deset nula nula.", "", None),
    # STT writes a number in digits as one token ("064") and it used to be glued to the time
    ("Subota u 10. 064 12", "", OTVOREN), ("Saturday at 10. 064 5", "", OTVOREN), ("Subota u deset. 064 12", "", OTVOREN),
    ("Subota u 10, 064 12", "", OTVOREN), ("U 10. 064 123", "", OTVOREN), ("Subota u 10.", "", None),
    ("Subota u deset, nula šest četiri pet pet pet nula jedan nula dva", "", None),
]:
    r = diktat_broja(t, pit)
    bad += r != oc
    print("OK " if r == oc else "FAIL", "diktat broja", repr(t), repr(pit), r)

for ref, hyp, oc in [
    ("broj nula šezdeset četiri, dvesta dvadeset dva, trideset tri, četrdeset četiri", "broj: 064 222 33 44.", 0),
    ("četvrtak u deset i trideset", "Četvrtak u deset i trideset.", 0),
    ("Da, tačno je.", "Да, тачно је.", 0),
    ("pet hiljada dinara", "5000 dinara", 0),
    ("hiljadu i po dinara", "1500 dinara", 0),
    ("htela bih da zakažem", "stala bih da zakažem", 1),
]:
    e, _ = wer(ref, hyp)
    ok = e == oc
    bad += not ok
    print("OK " if ok else "FAIL", "wer", repr(ref), repr(hyp), e)
# the price list and the negation stems of the knowledge base belong to the firm of the call (profile.FIRMA), not to one cache per process
_B = profile.BAZA.replace("kontrolni pregled 1500", "kontrolni pregled 1700")
_B = _B.replace("Privatnog parkinga nemamo", "Imamo privatni parking") if "Privatnog parkinga nemamo" in _B else _B


async def _firma(baza, tekst):
    if baza:
        profile.FIRMA.set(baza)
    await _asyncio.sleep(0)
    return (profile.cenovnik().get("kontrolni pregled"), policy.proveri(tekst), policy._osnove_baze_bez(),
            policy.proveri("To košta 1700 dinara."))


async def _dve_firme():
    return await _asyncio.gather(_firma(None, "Kontrolni pregled košta 1700 dinara."),
                                 _firma(_B, "Kontrolni pregled košta 1700 dinara."),
                                 _firma(None, "Kontrolni pregled košta 1500 dinara."))


_a, _b, _a2 = _asyncio.run(_dve_firme())
for ime, ok, det in [("firma A: own price list, 1500", _a[0] == frozenset({1500}) and _a2[1] is None, str(_a[0])),
                     ("firma A: 1700 is not its price", _a[1] is not None, str(_a[1])),
                     ("firma B: own price list 1700, its price passes", _b[0] == frozenset({1700}) and _b[1] is None,
                      f"{_b[0]} {_b[1]}"),
                     ("firma B: a price without a named service is checked against its own price list", _b[3] is None and _a[3] is not None,
                      f"{_b[3]} {_a[3]}"),
                     ("firma B: negation stems of its own knowledge base",
                      _b[2] != _a[2] or "Privatnog parkinga nemamo" not in profile.BAZA, ""),
                     ("no firm: the default test knowledge base", profile.cenovnik().get("kontrolni pregled") == frozenset({1500}), "")]:
    bad += not ok
    print("OK " if ok else "FAIL", ime, det)

# Service names in the conversation language are firm data, the "Nazivi usluga" section of the knowledge base.
# A hard-coded code table would feed the names of one dental practice into every firm's call, and a word-for-word
# calque of the Serbian name for scaling is not what a Russian speaker says
_B_BEZ = profile.BAZA[:profile.BAZA.index("- Nazivi usluga")] + profile.BAZA[profile.BAZA.index("- Plaćanje"):]


async def _usluge_firme(baza):
    profile.FIRMA.set(baza)
    await _asyncio.sleep(0)
    return profile.usluge_jezika("ru"), profile.nazivi_usluga("ru")


_bez, _bez_n = _asyncio.run(_usluge_firme(_B_BEZ))
_ru, _en = profile.nazivi_usluga("ru"), profile.nazivi_usluga("en")
for ime, ok, det in [
        ("services: every price list service has a ru and an en name", set(_ru) == set(profile.cenovnik()) == set(_en),
         f"ru {sorted(set(profile.cenovnik()) ^ set(_ru))} en {sorted(set(profile.cenovnik()) ^ set(_en))}"),
        ("services: the Russian name of scaling is the natural phrase, not the calque",
         _ru.get("skidanje kamenca i poliranje", "").startswith("снятие зубного камня")
         and "Скидани" not in profile.usluge_jezika("ru") and "снятие зубного камня" in profile.usluge_jezika("ru"),
         profile.usluge_jezika("ru")),
        ("services: the English name of scaling is scaling", _en.get("skidanje kamenca i poliranje") == "scaling and polishing"
         and "scaling and polishing" in profile.usluge_jezika("en"), profile.usluge_jezika("en")),
        ("services: a Serbian turn has no names line (the price list is already Serbian)", profile.usluge_jezika("sr") == "", ""),
        ("services: the policy recognizes every name as its own service (USLUGE_RECI)",
         all(re.search(profile.USLUGE_RECI[k], n, re.I) for d in (_ru, _en) for k, n in d.items()),
         [n for d in (_ru, _en) for k, n in d.items() if not re.search(profile.USLUGE_RECI[k], n, re.I)]),
        ("services: a foreign price next to a Russian or English name is refused, the own price passes",
         proveri("Снятие зубного камня и полировка стоит пять тысяч динаров.") is not None
         and proveri("Снятие зубного камня и полировка стоит четыре тысячи пятьсот динаров.") is None
         and proveri("Scaling and polishing costs five thousand dinars.") is not None
         and proveri("Scaling and polishing costs four thousand five hundred dinars.") is None, ""),
        ("services: a firm without a names section has no names line (foreign services do not leak in)",
         _bez == "" and _bez_n == {}, repr(_bez))]:
    bad += not ok
    print("OK " if ok else "FAIL", ime, det)

print("failures:", bad)
sys.exit(1 if bad else 0)

