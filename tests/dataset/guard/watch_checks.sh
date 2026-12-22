prev=""
while true; do
  s=$(gh pr checks 175 --repo LucaKro/cognitive_robot_abstract_machine 2>/dev/null || true)
  cur=$(printf '%s\n' "$s" | awk -F'\t' '$2!="pending" && $2!="" {print $1": "$2}' | sort)
  comm -13 <(printf '%s\n' "$prev") <(printf '%s\n' "$cur")
  prev=$cur
  if [ -n "$s" ] && ! printf '%s\n' "$s" | awk -F'\t' '{print $2}' | grep -q pending; then echo "ALL CHECKS DONE"; break; fi
  sleep 60
done
