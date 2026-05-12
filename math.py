var1 = input("input: ")


def decimal_to_binary(num):
    if num == 0:
        return "0"
    binary = ""
    while num > 0:
        binary = str(num % 2) + binary
        num //= 2
    return binary


print(decimal_to_binary(int(var1)))
