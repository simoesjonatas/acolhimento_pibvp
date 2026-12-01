import re


def only_digits(value: str) -> str:
	return re.sub(r'\D', '', (value or '').strip())


def chave_telefone(raw_number: str) -> str:
	"""Forma unica do numero, para comparar e garantir que nao se repete no banco.

	Tira a mascara, o DDI 55 e o 9o digito do celular: '(21) 99540-2373',
	'5521995402373' e '552195402373' viram todos '2195402373' (DDD + 8 digitos).
	Numero fora do padrao brasileiro fica so com os digitos.
	"""
	digits = only_digits(raw_number)
	if len(digits) in (12, 13) and digits.startswith('55'):
		digits = digits[2:]
	if len(digits) == 11 and digits[2] == '9':
		digits = digits[:2] + digits[3:]
	return digits


def build_phone_candidates(raw_number: str) -> set[str]:
	digits = only_digits(raw_number)
	if not digits:
		return set()

	candidates: set[str] = {digits}
	if digits.startswith('55'):
		br_local = digits[2:]
		candidates.add(br_local)
	else:
		br_local = digits
		candidates.add(f'55{digits}')

	if len(br_local) == 11 and br_local[2] == '9':
		without_ninth = br_local[:2] + br_local[3:]
		candidates.add(without_ninth)
		candidates.add(f'55{without_ninth}')
	elif len(br_local) == 10:
		with_ninth = br_local[:2] + '9' + br_local[2:]
		candidates.add(with_ninth)
		candidates.add(f'55{with_ninth}')

	return {item for item in candidates if item}


def find_pessoa_by_phone(raw_number: str, exclude_pk=None):
	"""A pessoa com esse numero (qualquer formato), pela chave indexada do banco."""
	from apps.acolhimento.models import PrimeiroContato

	chave = chave_telefone(raw_number)
	if not chave:
		return None
	queryset = PrimeiroContato.objects.filter(telefone_chave=chave)
	if exclude_pk is not None:
		queryset = queryset.exclude(pk=exclude_pk)
	return queryset.order_by('pk').first()


def criar_ou_obter_pelo_telefone(raw_number: str, **campos):
	"""(pessoa, criada): cria a pessoa do webhook ou devolve quem ja tem o numero.

	Duas mensagens da mesma pessoa chegando juntas disputavam o cadastro; agora o
	banco garante um numero por pessoa e quem perde a corrida usa o cadastro do outro.
	"""
	from django.db import IntegrityError, transaction

	from apps.acolhimento.models import PrimeiroContato

	pessoa = find_pessoa_by_phone(raw_number)
	if pessoa is not None:
		return pessoa, False
	try:
		with transaction.atomic():
			return PrimeiroContato.objects.create(**campos), True
	except IntegrityError:
		pessoa = find_pessoa_by_phone(raw_number)
		if pessoa is None:
			raise
		return pessoa, False


def phone_for_cadastro(raw_number: str) -> str:
	candidates = sorted(build_phone_candidates(raw_number), key=lambda item: (len(item), item), reverse=True)

	for candidate in candidates:
		if len(candidate) in (10, 11) and not candidate.startswith('55'):
			return candidate

	for candidate in candidates:
		if len(candidate) in (12, 13) and candidate.startswith('55'):
			return candidate[2:]

	digits = only_digits(raw_number)
	if len(digits) in (12, 13) and digits.startswith('55'):
		return digits[2:]
	return digits


def build_auto_nome_from_phone(raw_number: str) -> str:
	digits = only_digits(raw_number)
	suffix = digits[-4:] if len(digits) >= 4 else digits
	return f'Contato WhatsApp {suffix}'.strip()
